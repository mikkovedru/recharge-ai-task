"""Durable new-chat tasks executed only by a quota-checked monitor worker."""
from contextlib import closing
from dataclasses import asdict, replace
import json
import sqlite3
import subprocess
import time
import uuid

from .config import AppConfig, config_dir, TERMINAL_PROVIDERS
from .domain.errors import DeliveryUncertain, RechargeError, classify_execution_error
from .domain.outcomes import DeliveryOutcome
from .domain.statuses import TaskStatus, status_label
from .fs_security import ensure_private_sqlite, is_sqlite_initialized, mark_sqlite_initialized
from .targets import Target

_SCHEMA_VERSION = 2
_QUEUED_CHATS_STORE_TAG = "queued_chats"


def _db():
    db_path = config_dir() / "new-chats.sqlite"
    if is_sqlite_initialized(_QUEUED_CHATS_STORE_TAG, db_path):
        return sqlite3.connect(db_path, timeout=5)
    ensure_private_sqlite(db_path)
    db = sqlite3.connect(db_path, timeout=5)
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
                    db.execute("CREATE TABLE IF NOT EXISTS tasks (key TEXT PRIMARY KEY, phase TEXT NOT NULL, actual TEXT, completed TEXT NOT NULL DEFAULT '[]', detail TEXT NOT NULL DEFAULT '', owner INTEGER, owner_created_at REAL, queued_at REAL)")
                    existing_columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
                    for column, column_type in (("owner_created_at", "REAL"), ("queued_at", "REAL")):
                        if column not in existing_columns:
                            try:
                                db.execute(f"ALTER TABLE tasks ADD COLUMN {column} {column_type}")
                            except sqlite3.OperationalError as exc:
                                if "duplicate column" not in str(exc).lower():
                                    raise
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                db.commit()
            except BaseException:
                db.rollback()
                raise
    except BaseException:
        db.close()
        raise
    ensure_private_sqlite(db_path)
    mark_sqlite_initialized(_QUEUED_CHATS_STORE_TAG, db_path)
    return db


def _row_to_snapshot(row):
    return dict(
        phase=row[0],
        actual=json.loads(row[1]) if row[1] else None,
        completed=json.loads(row[2]),
        detail=row[3],
        owner=row[4],
        owner_created_at=row[5],
        queued_at=row[6],
    )


def snapshot(key):
    with closing(_db()) as db:
        row = db.execute("SELECT phase,actual,completed,detail,owner,owner_created_at,queued_at FROM tasks WHERE key=?", (key,)).fetchone()
    return _row_to_snapshot(row) if row else None


def snapshots(keys):
    """Return ``{key: snapshot_dict}`` for existing queued new-chat rows in one connection."""
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return {}
    result = {}
    chunk_size = 400
    with closing(_db()) as db:
        for idx in range(0, len(unique_keys), chunk_size):
            chunk = unique_keys[idx:idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"SELECT key,phase,actual,completed,detail,owner,owner_created_at,queued_at "
                f"FROM tasks WHERE key IN ({placeholders})",
                chunk,
            ).fetchall()
            for row in rows:
                result[row[0]] = _row_to_snapshot(row[1:])
    return result


def _update(key, *, phase, actual=None, completed=(), detail="", owner=None, owner_created_at=None):
    with closing(_db()) as db, db:
        db.execute("UPDATE tasks SET phase=?,actual=COALESCE(?,actual),completed=?,detail=?,owner=?,owner_created_at=? WHERE key=?",
                   (phase, json.dumps(actual.to_dict()) if actual else None, json.dumps(sorted(completed)), detail, owner, owner_created_at, key))


def queue_chat(request):
    """Save instructions and panel membership without contacting a provider."""
    from .new_chat import NewChatResult
    from .targets import codex_home
    request.validate()
    profile = request.profile
    if request.provider == "codex":
        profile = profile or str(codex_home().resolve())
    elif request.provider == "claude":
        from .claude import claude_home
        profile = str(claude_home())
    elif request.provider == "muse":
        from .session_catalog import muse_home
        profile = str(muse_home())
    elif request.provider == "antigravity":
        from .antigravity import antigravity_cli_home
        profile = str(antigravity_cli_home())
    elif request.provider == "opencode":
        from .opencode import opencode_data_home
        profile = str(opencode_data_home())
    elif request.provider == "gemini":
        from .google_ai import gemini_home
        profile = str(gemini_home())
    identity = str(uuid.uuid4())
    title = (request.message or request.goal).strip().splitlines()[0][:80]
    now = time.time()
    target = Target("new_chat", identity, title, provider=request.provider, cwd=request.cwd, instance=profile,
        new_chat=asdict(request), send_prompt=bool(request.message), send_goal=bool(request.goal),
        custom_prompt=request.message or None, custom_prompt_once=identity if request.message else "",
        project_name=request.project_name,
        task_status=status_label(TaskStatus.QUEUED),
        goal_status=status_label(TaskStatus.QUEUED if request.goal else TaskStatus.NO_GOAL),
        last_active_at=now,
        status="Queued — waiting for monitoring and available quota")
    with closing(_db()) as db, db:
        db.execute("INSERT INTO tasks(key,phase,queued_at) VALUES (?,'queued',?)", (target.key, now))
    def _add_target(config: AppConfig) -> None:
        keys = [t.key for t in config.chosen_targets()]
        config.desktop_targets = [*(config.desktop_targets or []), target.to_dict()]
        config.recipient_keys = [*keys, target.key]
        config.mode = "desktop"

    AppConfig.update(_add_target)
    if request.provider in ("opencode", "gemini"):
        detail = ("New chat queued in Targets & actions. It will be created while monitoring is on, "
                  "after the grace period. This provider has no shared quota to verify.")
    else:
        detail = ("New chat queued in Targets & actions. It will be created only while monitoring is on, "
                  "after quota is verified and the grace period has passed.")
    return NewChatResult(detail, target)


def _hydrate_from_snapshot(target, row):
    if row is None:
        return replace(target, task_status=status_label(TaskStatus.NEEDS_ATTENTION), status="New-chat checkpoint is missing; creation blocked")
    if row["actual"]:
        actual = Target.from_dict(row["actual"]).with_preferences(target)
        actual = replace(actual, tracking_key=target.key, new_chat=target.new_chat)
    else:
        actual = target
    phase = row["phase"]
    if phase == "started":
        return actual
    status = {"queued": "Queued — waiting for monitoring and available quota", "creating": "Creating chat",
              "created": "Chat created — waiting for startup delivery", "uncertain": "Needs attention — startup unconfirmed",
              "launched": "Terminal launched — prompt acceptance unconfirmed"}.get(phase, phase)
    if target.provider in TERMINAL_PROVIDERS and phase == "queued":
        status = "Queued — verified quota unavailable for this provider"
    task_state = TaskStatus.QUEUED if phase == "queued" else TaskStatus.NEEDS_ATTENTION if phase in {"uncertain", "launched"} else TaskStatus.STARTING
    return replace(actual, task_status=status_label(task_state),
                   status=status + (": " + row["detail"] if row["detail"] else ""),
                   goal_status=status_label(TaskStatus.QUEUED) if target.send_goal and phase == "queued" else actual.goal_status)


def hydrate(target):
    row = snapshot(target.key)
    if row is None:
        return _hydrate_from_snapshot(target, None)
    if row["owner"]:
        from .delivery_policy import UsageLedger
        if not UsageLedger._owner_alive(row["owner"], row["owner_created_at"]):
            _update(target.key, phase="uncertain", completed=row["completed"], detail="Worker stopped during startup; inspect before retrying")
            row = snapshot(target.key)
    return _hydrate_from_snapshot(target, row)


def hydrate_many(targets):
    """Batch-hydrate targets with queued new-chat checkpoints using bulk SQLite queries."""
    items = list(targets)
    new_chat_keys = [t.key for t in items if t.new_chat is not None]
    if not new_chat_keys:
        return items
    rows = snapshots(new_chat_keys)
    dead_updates = {}
    for target in items:
        if target.new_chat is None:
            continue
        row = rows.get(target.key)
        if row and row["owner"] and target.key not in dead_updates:
            from .delivery_policy import UsageLedger
            if not UsageLedger._owner_alive(row["owner"], row["owner_created_at"]):
                dead_updates[target.key] = row
    if dead_updates:
        detail = "Worker stopped during startup; inspect before retrying"
        with closing(_db()) as db, db:
            for key, row in dead_updates.items():
                actual = Target.from_dict(row["actual"]) if row["actual"] else None
                db.execute(
                    "UPDATE tasks SET phase=?,actual=COALESCE(?,actual),completed=?,detail=?,owner=?,owner_created_at=? WHERE key=?",
                    ("uncertain", json.dumps(actual.to_dict()) if actual else None,
                     json.dumps(sorted(row["completed"])), detail, None, None, key),
                )
            unique_dead = list(dead_updates)
            placeholders = ",".join("?" for _ in unique_dead)
            refreshed = db.execute(
                f"SELECT key,phase,actual,completed,detail,owner,owner_created_at,queued_at "
                f"FROM tasks WHERE key IN ({placeholders})",
                unique_dead,
            ).fetchall()
            for row in refreshed:
                rows[row[0]] = _row_to_snapshot(row[1:])
    return [
        _hydrate_from_snapshot(target, rows.get(target.key)) if target.new_chat is not None else target
        for target in items
    ]


def needs_start(target):
    if target.new_chat is None:
        return False
    row = snapshot(target.key)
    return bool(row and row["phase"] in {"queued", "created"})


def execute(target, default_message, *, still_enabled=lambda: True, startup_only=False):
    """Called by monitoring after its fresh quota/grace checks; never by Send now."""
    from .new_chat import NewChatRequest, start_chat
    from .target_delivery import DeliveryResult, send_signals
    from .delivery_policy import ActionBudget, UsageLedger, current_process_identity, effective_message
    from .activity import record
    if not still_enabled():
        return DeliveryResult(target, False, "Monitoring stopped before delivery", retryable=True)
    row = snapshot(target.key)
    if row is None or row["phase"] in {"uncertain", "launched"}:
        return DeliveryResult(target, False, (row or {}).get("detail") or "New-chat startup requires inspection", retryable=False, uncertain=True)
    if row["phase"] == "started":
        if startup_only:
            return DeliveryResult(target, True, "This new chat has already started", skipped=True)
        return send_signals([replace(hydrate(target), new_chat=None)], default_message)[0]
    # Claim and retain any previous native identity across crashes/restarts.
    identity = current_process_identity()
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT phase,owner,owner_created_at FROM tasks WHERE key=?", (target.key,)).fetchone()
        if current[0] != row["phase"]:
            return DeliveryResult(target, True, "Startup state changed; another worker handled this task", skipped=True)
        if current[0] == "creating" or current[1]:
            if not UsageLedger._owner_alive(current[1], current[2]):
                db.execute(
                    "UPDATE tasks SET phase='uncertain',owner=NULL,owner_created_at=NULL,detail='Worker stopped during startup; inspect before retrying' WHERE key=?",
                    (target.key,),
                )
            return DeliveryResult(target, False, "Another startup is in progress or stopped without confirmation; inspect this task", retryable=False, uncertain=True)
        db.execute("UPDATE tasks SET owner=?,owner_created_at=? WHERE key=?", (identity.pid, identity.created_at, target.key))
    completed = set(row["completed"])
    actual = Target.from_dict(row["actual"]) if row["actual"] else None
    phase = "created" if actual else "queued"
    try:
        settings = AppConfig.load()
        prompt, goal = target.signal_actions()
        prompt, goal = prompt and "prompt" not in completed, goal and "goal" not in completed
        if not prompt and not goal:
            return DeliveryResult(target, True, "No initial actions enabled", skipped=True)
        message = effective_message(target, default_message) if prompt else ""
        budget = ActionBudget(UsageLedger(), target, settings, source="automatic", message=message, default_message=default_message)
        if any(not budget.available(action) for action, enabled in (("prompt", prompt), ("goal", goal)) if enabled):
            return DeliveryResult(target, True, "Waiting for initial action allowances", skipped=True)
        request = NewChatRequest.from_dict(target.new_chat)
        request = replace(request, message=message, goal=request.goal if goal else "")
        if not actual:
            if not still_enabled():
                return DeliveryResult(target, False, "Monitoring stopped before new-chat creation", retryable=True)
            phase = "creating"
            _update(target.key, phase=phase, completed=completed, owner=identity.pid, owner_created_at=identity.created_at)
            def allocated(created):
                nonlocal actual
                actual = created
                _update(target.key, phase="creating", actual=created, completed=completed, owner=identity.pid, owner_created_at=identity.created_at)
            if target.provider == "codex":
                created = start_chat(request, send_initial=False, allocated=allocated)
                actual = created.target
                phase = "created"
                _update(target.key, phase=phase, actual=actual, completed=completed, owner=identity.pid, owner_created_at=identity.created_at)
            elif target.provider == "antigravity":
                primary_action = "goal" if goal and not prompt else "prompt"
                created = budget.perform(primary_action, lambda: start_chat(request, allocated=allocated))
                actual = created.target
                completed.add(primary_action)
                if goal and prompt:
                    budget.perform("goal", lambda: "Antigravity /goal started with initial message")
                    budget.confirm_goal()
                    completed.add("goal")
                elif goal:
                    budget.confirm_goal()
                phase = "started"
                _update(target.key, phase=phase, actual=actual, completed=completed, detail=created.detail, owner=identity.pid, owner_created_at=identity.created_at)
                return DeliveryResult(hydrate(target), True, created.detail, completed_actions=tuple(sorted(completed)))
            elif target.provider in ("opencode", "gemini"):
                # No shared quota exists to gate on; the provider monitor
                # worker calls this only after its grace period. Neither
                # provider has native Goals, so the message is the only action.
                created = budget.perform("prompt", lambda: start_chat(request, allocated=allocated))
                actual = created.target
                completed.add("prompt")
                phase = "started"
                _update(target.key, phase=phase, actual=actual, completed=completed, detail=created.detail, owner=identity.pid, owner_created_at=identity.created_at)
                return DeliveryResult(hydrate(target), True, created.detail, completed_actions=tuple(sorted(completed)))
            else:
                def launch():
                    result = start_chat(request)
                    raise DeliveryUncertain(result.detail)
                try:
                    budget.perform("prompt", launch)
                except DeliveryUncertain as exc:
                    phase = "launched"
                    _update(target.key, phase=phase, completed=completed, detail=str(exc), owner=identity.pid, owner_created_at=identity.created_at)
                    return DeliveryResult(target, False, str(exc), retryable=False, uncertain=True)
        if not still_enabled():
            return DeliveryResult(target, False, "Monitoring stopped; created chat retained without sending", retryable=True)
        routed = replace(actual.with_preferences(target), tracking_key=target.key, new_chat=None,
                         send_prompt=prompt, send_goal=goal)
        result = send_signals([routed], default_message, initial_goal=goal)[0]
        completed.update(result.completed_actions)
        phase = "uncertain" if result.uncertain else "started" if all(
            action in completed for action, enabled in zip(("prompt", "goal"), target.signal_actions()) if enabled) else "created"
        if getattr(result, "terminal_state", "") == "complete":
            phase = "started"  # Completed work needs no outstanding initial signal.
        _update(target.key, phase=phase, actual=actual, completed=completed, detail=result.detail, owner=identity.pid, owner_created_at=identity.created_at)
        return replace(result, target=hydrate(target))
    except DeliveryUncertain as exc:
        if getattr(exc, "target", None):
            actual = exc.target
        _update(target.key, phase="uncertain", actual=actual, completed=completed, detail=str(exc), owner=identity.pid, owner_created_at=identity.created_at)
        from .delivery_status import append_status
        record(target, "automatic", "startup", "uncertain", append_status(str(exc), target))
        return DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.UNCERTAIN)
    except (RechargeError, OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        uncertain = phase == "creating" or getattr(exc, "attempted", False)
        outcome = DeliveryOutcome.UNCERTAIN if uncertain else classify_execution_error(exc)
        phase = "uncertain" if uncertain else phase
        if getattr(exc, "target", None):
            actual = exc.target
        _update(target.key, phase=phase, actual=actual, completed=completed, detail=str(exc), owner=identity.pid, owner_created_at=identity.created_at)
        from .delivery_status import append_status
        record(target, "automatic", "startup", "uncertain" if uncertain else "failed", append_status(str(exc), target))
        return DeliveryResult(target, detail=str(exc), outcome=outcome)
    finally:
        with closing(_db()) as db, db:
            db.execute(
                "UPDATE tasks SET owner=NULL,owner_created_at=NULL WHERE key=? AND owner=? AND owner_created_at IS ?",
                (target.key, identity.pid, identity.created_at),
            )
