"""Per-target policies and durable, process-safe continuation allowances."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
import sqlite3
import os
import sys
import time

import psutil

from .config import config_dir
from .codex_ipc import DeliveryUncertain
from .fs_security import (
    ensure_private_sqlite,
    is_sqlite_initialized,
    mark_sqlite_initialized,
    read_sqlite_user_version,
)
from .storage.database import is_unified_db_initialized, open_recharge_db, recharge_db_path
from .storage.revisions import bump_revision

_SCHEMA_VERSION = 2
_LEDGER_STORE_TAG = "delivery_ledger"


class LimitReached(RuntimeError):
    pass


class EmptyMessageDraft(ValueError):
    """A temporary draft, including a consumed one-use message's fallback."""


def effective_limit(target, action, config):
    override = getattr(target, action + "_limit")
    value = getattr(config, action + "_limit") if override is None else override
    if value is None or value == -1:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"Invalid {action} limit")
    return value


def effective_message(target, default, *, once_states=None):
    if target.custom_prompt is None:
        return default
    if target.custom_prompt_once:
        state = (
            once_states.get((target.key, target.custom_prompt_once))
            if once_states is not None
            else UsageLedger().once_state(target.key, target.custom_prompt_once)
        )
        if state not in {None, "failed"}:
            return default
    return target.custom_prompt


def clear_consumed_custom_prompt(target):
    """The delivery ledger is authoritative, including across worker restarts.

    Do not rewrite settings from the worker: a concurrent editor may have armed
    a newer token. Normalizing the matching consumed token preserves those edits.
    """
    if target.custom_prompt_once and UsageLedger().once_state(target.key, target.custom_prompt_once) in {"sent", "uncertain"}:
        return replace(target, custom_prompt=None, custom_prompt_once="")
    return target


def clear_consumed_custom_prompts(targets, *, ledger=None, once_states=None):
    """Batch-normalize consumed one-use custom prompts using a single ledger query."""
    items = list(targets)
    if once_states is None:
        pairs = [(t.key, t.custom_prompt_once) for t in items if t.custom_prompt_once]
        if not pairs:
            return items
        once_states = (ledger if ledger is not None else UsageLedger()).once_states(pairs)
    result = []
    for target in items:
        if target.custom_prompt_once and once_states.get((target.key, target.custom_prompt_once)) in {"sent", "uncertain"}:
            result.append(replace(target, custom_prompt=None, custom_prompt_once=""))
        else:
            result.append(target)
    return result


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    created_at: float | None = None


def process_create_time(pid: int) -> float | None:
    if type(pid) is not int or pid <= 0:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error, OSError):
        return None


def current_process_identity() -> ProcessIdentity:
    pid = os.getpid()
    try:
        created_at = float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError):
        created_at = None
    return ProcessIdentity(pid=pid, created_at=created_at)


@dataclass(frozen=True)
class Usage:
    used: int = 0
    uncertain: int = 0

    def describe(self, limit):
        remaining = "unlimited" if limit is None else f"{max(0, limit - self.used)} left of {limit}"
        return f"{self.used} used · {remaining}" + (f" · {self.uncertain} unconfirmed" if self.uncertain else "")


class UsageLedger:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else recharge_db_path()
        self._unified = path is None or self.path.name == "recharge.sqlite"
        if self._unified:
            if is_unified_db_initialized(self.path):
                return
            with closing(open_recharge_db(self.path, timeout=5.0, verify_schema=True)):
                pass
            return
        if is_sqlite_initialized(_LEDGER_STORE_TAG, self.path):
            return
        ensure_private_sqlite(self.path)
        header_version = read_sqlite_user_version(self.path)
        check_existing = header_version is not None and header_version >= _SCHEMA_VERSION
        deadline = time.monotonic() + 5
        while True:
            try:
                self._initialize(
                    timeout=min(2, max(0, deadline - time.monotonic())),
                    check_existing=check_existing,
                )
                return
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                busy = (code & 0xFF) == 5 if isinstance(code, int) else str(exc) == "database is locked"
                remaining = deadline - time.monotonic()
                if not busy or remaining <= 0:
                    raise
                time.sleep(min(.02, remaining))

    @staticmethod
    def _schema_ready(db):
        if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            return False
        attempt_cols = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
        if not {"owner_pid", "owner_created_at"}.issubset(attempt_cols):
            return False
        once_cols = {row[1] for row in db.execute("PRAGMA table_info(custom_once)")}
        return "owner_created_at" in once_cols

    def _initialize(self, timeout, *, check_existing=False):
        with self.connection(timeout=timeout) as db:
            if check_existing and self._schema_ready(db):
                pass
            else:
                db.execute("BEGIN IMMEDIATE")
                if not self._schema_ready(db):
                    db.execute("CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL, owner_pid INTEGER, owner_created_at REAL)")
                    attempt_cols = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
                    if "owner_pid" not in attempt_cols:
                        db.execute("ALTER TABLE attempts ADD COLUMN owner_pid INTEGER")
                    if "owner_created_at" not in attempt_cols:
                        db.execute("ALTER TABLE attempts ADD COLUMN owner_created_at REAL")
                    db.execute("CREATE INDEX IF NOT EXISTS attempts_target ON attempts(target,action,state)")
                    db.execute("CREATE TABLE IF NOT EXISTS custom_once (target TEXT NOT NULL, token TEXT NOT NULL, attempt INTEGER NOT NULL, state TEXT NOT NULL, owner_pid INTEGER, owner_created_at REAL, PRIMARY KEY(target,token))")
                    if "owner_created_at" not in {row[1] for row in db.execute("PRAGMA table_info(custom_once)")}:
                        db.execute("ALTER TABLE custom_once ADD COLUMN owner_created_at REAL")
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        ensure_private_sqlite(self.path)
        mark_sqlite_initialized(_LEDGER_STORE_TAG, self.path)

    @contextmanager
    def connection(self, timeout=2):
        if self._unified:
            db = open_recharge_db(self.path, timeout=timeout)
        else:
            if not is_sqlite_initialized(_LEDGER_STORE_TAG, self.path):
                ensure_private_sqlite(self.path)
            db = sqlite3.connect(self.path, timeout=timeout)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _usage(db, key, action):
        used, uncertain = db.execute("SELECT COUNT(*), COALESCE(SUM(state IN ('pending','uncertain')),0) FROM attempts WHERE target=? AND action=? AND state!='failed'", (key, action)).fetchone()
        return Usage(used, uncertain)

    def usage(self, key, action):
        with self.connection() as db:
            return self._usage(db, key, action)

    def snapshot(self):
        with self.connection() as db:
            return {(key, action): Usage(used, uncertain) for key, action, used, uncertain in db.execute(
                "SELECT target,action,COUNT(*),SUM(state IN ('pending','uncertain')) FROM attempts WHERE state!='failed' GROUP BY target,action")}

    def reserve(self, key, action, limit, *, idempotency_key=None):
        identity = current_process_identity()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if limit is not None and self._usage(db, key, action).used >= limit:
                raise LimitReached(f"{action.title()} limit reached")
            if self._unified:
                attempt = db.execute(
                    "INSERT INTO attempts(target,action,state,created,owner_pid,owner_created_at,idempotency_key) "
                    "VALUES (?,?, 'pending', ?,?,?,?)",
                    (key, action, time.time(), identity.pid, identity.created_at, idempotency_key),
                ).lastrowid
                bump_revision("allowance", conn=db)
                return attempt
            return db.execute(
                "INSERT INTO attempts(target,action,state,created,owner_pid,owner_created_at) "
                "VALUES (?,?, 'pending', ?,?,?)",
                (key, action, time.time(), identity.pid, identity.created_at),
            ).lastrowid

    def finish(self, attempt, state, detail=""):
        with self.connection() as db:
            db.execute("UPDATE attempts SET state=?,detail=? WHERE id=?", (state, detail, attempt))
            db.execute("UPDATE custom_once SET state=? WHERE attempt=? AND state='pending'", (state, attempt))
            if self._unified:
                bump_revision("allowance", conn=db)

    def once_state(self, key, token):
        with self.connection() as db:
            row = db.execute("SELECT state,owner_pid,owner_created_at FROM custom_once WHERE target=? AND token=?", (key, token)).fetchone()
        if row is None:
            return None
        state, owner, created_at = row
        return "uncertain" if state == "pending" and not self._owner_alive(owner, created_at) else state

    def once_states(self, pairs):
        """Return ``{(target_key, token): state}`` for existing one-use claims in one connection."""
        unique_pairs = list(dict.fromkeys((key, token) for key, token in pairs if token))
        if not unique_pairs:
            return {}
        states = {}
        chunk_size = 400
        with self.connection() as db:
            for idx in range(0, len(unique_pairs), chunk_size):
                chunk = unique_pairs[idx:idx + chunk_size]
                placeholders = ",".join("(?,?)" for _ in chunk)
                params = [value for pair in chunk for value in pair]
                rows = db.execute(
                    f"SELECT target,token,state,owner_pid,owner_created_at FROM custom_once "
                    f"WHERE (target,token) IN ({placeholders})",
                    params,
                ).fetchall()
                for target_key, token, state, owner, created_at in rows:
                    states[(target_key, token)] = (
                        "uncertain"
                        if state == "pending" and not self._owner_alive(owner, created_at)
                        else state
                    )
        return states

    def reserve_prompt(self, target, limit, message, default, *, idempotency_key=None):
        # The allowance and one-use claim share a transaction. Separate workers
        # cannot both reserve the custom text, even with unlimited allowances.
        token = target.custom_prompt_once if target.custom_prompt is not None else ""
        identity = current_process_identity()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if limit is not None and self._usage(db, target.key, "prompt").used >= limit:
                raise LimitReached("Prompt limit reached")
            previous = db.execute("SELECT state FROM custom_once WHERE target=? AND token=?", (target.key, token)).fetchone() if token else None
            custom = bool(token and (previous is None or previous[0] == "failed"))
            text = target.custom_prompt if custom else default if token else message
            if not text.strip():
                raise EmptyMessageDraft("Prompt message cannot be empty")
            if self._unified:
                attempt = db.execute(
                    "INSERT INTO attempts(target,action,state,created,owner_pid,owner_created_at,idempotency_key) "
                    "VALUES (?, 'prompt', 'pending', ?, ?, ?, ?)",
                    (target.key, time.time(), identity.pid, identity.created_at, idempotency_key),
                ).lastrowid
            else:
                attempt = db.execute(
                    "INSERT INTO attempts(target,action,state,created,owner_pid,owner_created_at) "
                    "VALUES (?, 'prompt', 'pending', ?, ?, ?)",
                    (target.key, time.time(), identity.pid, identity.created_at),
                ).lastrowid
            if custom:
                db.execute(
                    "INSERT OR REPLACE INTO custom_once(target,token,attempt,state,owner_pid,owner_created_at) VALUES (?,?,?,'pending',?,?)",
                    (target.key, token, attempt, identity.pid, identity.created_at),
                )
            if self._unified:
                bump_revision("allowance", conn=db)
            return attempt, text

    def reset(self, keys):
        key_list = list(keys)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for key in key_list:
                owners = db.execute("SELECT owner_pid,owner_created_at FROM attempts WHERE target=? AND state='pending'", (key,)).fetchall()
                if any(self._owner_alive(pid, created_at) for pid, created_at in owners):
                    raise ValueError("A delivery is still in progress. Wait for it to finish before resetting counts.")
                db.execute("UPDATE custom_once SET state='uncertain' WHERE target=? AND state='pending'", (key,))
                db.execute("DELETE FROM attempts WHERE target=?", (key,))
            if self._unified and key_list:
                bump_revision("allowance", conn=db)

    @staticmethod
    def _pid_exists_fallback(pid):
        if sys.platform == "win32":
            import ctypes
            kernel = ctypes.windll.kernel32
            kernel.OpenProcess.restype = ctypes.c_void_p
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                return bool(kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))) and code.value == 259
            finally:
                kernel.CloseHandle(ctypes.c_void_p(handle))
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    @staticmethod
    def _owner_alive(pid, created_at=None):
        if type(pid) is not int or pid <= 0:
            return False
        try:
            proc = psutil.Process(pid)
            if proc.status() == psutil.STATUS_ZOMBIE:
                return False
            alive = True
        except psutil.ZombieProcess:
            return False
        except psutil.NoSuchProcess:
            return False
        except (psutil.AccessDenied, psutil.Error, OSError):
            alive = UsageLedger._pid_exists_fallback(pid)
        if not alive:
            return False
        if created_at is not None:
            actual_created = process_create_time(pid)
            if actual_created is not None and abs(actual_created - float(created_at)) > 1.0:
                return False
        return True


class ActionBudget:
    def __init__(
        self,
        ledger,
        target,
        config,
        *,
        source="automatic",
        message="",
        default_message="",
        idempotency_store=None,
        recovery_cycle: str = "",
    ):
        import uuid
        from .storage.idempotency import IdempotencyStore

        self.ledger, self.target, self.config = ledger, target, config
        self.source, self.message = source, message
        self.default_message = default_message
        self.completed = set()
        self.attempted = set()
        self.outcomes = {}
        self.attempt_ids = {}
        self.idempotency_keys = {}
        self._explicit_cycle = bool(recovery_cycle)
        self.recovery_cycle = recovery_cycle or uuid.uuid4().hex
        if idempotency_store is not None:
            self.idempotency_store = idempotency_store
        elif getattr(ledger, "_unified", False):
            self.idempotency_store = IdempotencyStore(ledger.path)
        else:
            self.idempotency_store = None

    def report(self, action, status, detail=""):
        from .activity import record
        from .delivery_status import append_status
        self.outcomes[action] = status
        if status in {"accepted", "verified", "skipped", "failed", "uncertain"}:
            detail = append_status(detail, self.target)
        record(self.target, self.source, action, status, detail, self.message if action == "prompt" else "")

    def mark_uncertain(self, action, detail):
        attempt = self.attempt_ids.get(action)
        if attempt is not None:
            self._finish(attempt, "uncertain", detail)
        idem_key = self.idempotency_keys.get(action)
        if self.idempotency_store is not None and idem_key:
            try:
                from .domain.outcomes import DeliveryOutcome
                self.idempotency_store.mark_outcome(idem_key, DeliveryOutcome.UNCERTAIN, detail=detail)
            except Exception:
                pass
        self.report(action, "uncertain", detail)

    def confirm_goal(self):
        self.completed.add("goal")
        self.report("goal", "verified" if "goal" in self.attempted else "skipped",
                    "Native Goal activation verified" if "goal" in self.attempted else "Goal already active; no activation needed")

    def limit(self, action):
        return effective_limit(self.target, action, self.config)

    def available(self, action):
        usage = self.ledger.usage(self.target.key, action)
        limit = self.limit(action)
        return limit is None or usage.used < limit

    def perform(self, action, operation):
        from .domain.outcomes import DeliveryOutcome
        from .storage.idempotency import make_operation_key

        idem_key = None
        if self.idempotency_store is not None:
            op_key = make_operation_key(
                provider=self.target.provider,
                profile=self.target.instance or "",
                session_key=self.target.key,
                recovery_cycle=self.recovery_cycle,
                action=action,
            )
            token = self.target.custom_prompt_once if action == "prompt" and self.target.custom_prompt is not None else ""
            # When an unconfirmed one-use custom prompt falls back to the default message
            # without an explicit recovery_cycle, keep the one-use token un-replayed while
            # allowing the default prompt fallback.
            once_fallback = bool(
                action == "prompt"
                and not self._explicit_cycle
                and token
                and self.ledger.once_state(self.target.key, token) in {"sent", "uncertain"}
            )
            rec = self.idempotency_store.reserve(
                op_key,
                one_use_token="" if once_fallback else token,
                check_session_uncertain=not once_fallback,
            )
            idem_key = rec.idempotency_key
            self.idempotency_keys[action] = idem_key

        try:
            if action == "prompt" and self.target.custom_prompt_once:
                if self.ledger._unified or idempotency_key_accepted(self.ledger.reserve_prompt):
                    attempt, self.message = self.ledger.reserve_prompt(
                        self.target, self.limit(action), self.message, self.default_message, idempotency_key=idem_key
                    )
                else:
                    attempt, self.message = self.ledger.reserve_prompt(
                        self.target, self.limit(action), self.message, self.default_message
                    )
            else:
                if self.ledger._unified or idempotency_key_accepted(self.ledger.reserve):
                    attempt = self.ledger.reserve(
                        self.target.key, action, self.limit(action), idempotency_key=idem_key
                    )
                else:
                    attempt = self.ledger.reserve(self.target.key, action, self.limit(action))
        except BaseException as exc:
            if self.idempotency_store is not None and idem_key:
                try:
                    self.idempotency_store.mark_outcome(idem_key, DeliveryOutcome.CANCELLED, detail=str(exc))
                except Exception:
                    pass
            raise

        self.attempted.add(action)
        self.attempt_ids[action] = attempt
        self.report(action, "attempting")
        if self.idempotency_store is not None and idem_key:
            self.idempotency_store.mark_dispatched(idem_key)
        try:
            result = operation()
        except DeliveryUncertain as exc:
            self._finish(attempt, "uncertain", str(exc), idem_key=idem_key)
            self.report(action, "uncertain", str(exc))
            raise
        except BaseException as exc:
            # A hard process stop leaves the reserved slot pending. A normal
            # definitive rejection releases it; uncertain outcomes keep it used.
            if isinstance(exc, Exception):
                self._finish(attempt, "failed", str(exc), idem_key=idem_key)
                self.report(action, "failed", str(exc))
            raise
        if hasattr(result, "target") and getattr(result, "target", None) is not None:
            self.target = result.target
        if hasattr(result, "success") and (not result.success or result.skipped):
            state = "uncertain" if getattr(result, "uncertain", False) else "failed"
            self._finish(attempt, state, result.detail, idem_key=idem_key, skipped=bool(result.skipped))
            self.report(action, "skipped" if result.skipped else state, result.detail)
        else:
            self._finish(attempt, "sent", idem_key=idem_key)
            if action != "goal":
                self.completed.add(action)
            self.report(action, "accepted", "Native activation accepted; verifying" if action == "goal" else f"{self.target.provider.title()} accepted the message")
        return result

    def _finish(self, attempt, state, detail="", *, idem_key=None, skipped=False):
        from .domain.outcomes import DeliveryOutcome
        if self.idempotency_store is not None and idem_key:
            outcome = (
                DeliveryOutcome.ALREADY_SATISFIED
                if skipped
                else DeliveryOutcome.UNCERTAIN
                if state == "uncertain"
                else DeliveryOutcome.ACCEPTED
                if state == "sent"
                else DeliveryOutcome.PERMANENTLY_REJECTED
            )
            try:
                self.idempotency_store.mark_outcome(idem_key, outcome, detail=detail)
            except Exception:
                pass
        try:
            self.ledger.finish(attempt, state, detail)
        except Exception as exc:
            if self.idempotency_store is not None and idem_key:
                try:
                    self.idempotency_store.mark_outcome(idem_key, DeliveryOutcome.UNCERTAIN, detail=str(exc))
                except Exception:
                    pass
            raise DeliveryUncertain("Delivery outcome could not be saved; allowance remains reserved. Check this chat before retrying.") from exc


def idempotency_key_accepted(fn) -> bool:
    import inspect
    try:
        return "idempotency_key" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def status_advice(target, *, manual=False):
    """Explain cached status; delivery rechecks the native state before Goal."""
    prompt, goal = target.signal_actions()
    if not goal:
        return "Message delivery attempted regardless of task/goal status" if prompt else "No actions selected"
    if target.kind != "thread" and not (target.kind == "session" and target.provider == "antigravity"):
        return "Goal requires a chat ID"
    if target.goal_status in {"Blocked", "Budget limited", "Complete", "No goal"}:
        return f"Goal skipped: {target.goal_status.lower()}" + ("; message still selected" if prompt else "")
    if not manual and target.goal_status == "Paused":
        return "Automatic Goal skips intentional pauses" + ("; message still selected" if prompt else "")
    if not manual and (target.task_status == "Running" or target.task_status.startswith("Waiting for")):
        return "Automatic Goal skips running/waiting tasks" + ("; message still selected" if prompt else "")
    if target.goal_status == "Active":
        return "Goal already active; no activation needed" + ("; message still sends" if prompt else "")
    return "Goal state verified live before activation" + (" → then send message regardless of Goal outcome" if prompt else "")


def planned_actions(target, config, usage, message, *, manual=False):
    """Readable preview from the latest snapshot; native delivery rechecks it."""
    prompt, goal = target.signal_actions()
    pl, gl = effective_limit(target, "prompt", config), effective_limit(target, "goal", config)
    goal_blocked = goal and gl is not None and usage.get((target.key, "goal"), Usage()).used >= gl
    message_blocked = prompt and pl is not None and usage.get((target.key, "prompt"), Usage()).used >= pl
    prompt = prompt and not message_blocked
    if prompt and not message.strip():
        return "Withheld: message is empty"
    reason = "limit reached" if goal_blocked else ""
    if goal and not reason:
        if target.goal_status in {"Blocked", "Budget limited", "Complete", "No goal"}:
            reason = target.goal_status.lower()
        elif not manual and target.goal_status == "Paused":
            reason = "paused"
        elif not manual and (target.task_status == "Running" or target.task_status.startswith("Waiting for")):
            reason = "task running/waiting"
        elif target.goal_status == "Active":
            reason = "already active"
    if goal and not reason:
        plan = "Verify/resume Goal" + (" → Message" if prompt else "")
    elif goal:
        plan = f"Goal: {reason}" + (" → Message" if prompt else " (no activation)")
    else:
        plan = "Message" if prompt else "No delivery"
    return plan + ("; message limit reached" if message_blocked else "")


def invalid_messages(targets, default, config):
    """Empty drafts only block actions that still have a message allowance."""
    prompt_targets = [t for t in targets if t.signal_actions()[0]]
    if not prompt_targets:
        return []
    pairs = [
        (t.key, t.custom_prompt_once)
        for t in prompt_targets
        if t.custom_prompt is not None and t.custom_prompt_once
    ]
    ledger = UsageLedger() if pairs else None
    once_states = ledger.once_states(pairs) if pairs else {}
    candidates = [t for t in prompt_targets if not effective_message(t, default, once_states=once_states).strip()]
    if not candidates:
        return []
    usage = (ledger if ledger is not None else UsageLedger()).snapshot()
    invalid = []
    for target in candidates:
        pl = effective_limit(target, "prompt", config)
        if pl is not None and usage.get((target.key, "prompt"), Usage()).used >= pl:
            continue
        invalid.append(target)
    return invalid
