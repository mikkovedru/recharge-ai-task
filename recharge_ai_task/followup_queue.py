"""Durable per-chat follow-up messages and goals with hybrid native/watched dispatch."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, replace
import logging
from pathlib import Path
import sqlite3
import time
import uuid

from .activity import record as record_activity
from .config import TERMINAL_PROVIDERS, config_dir
from .delivery_status import append_status
from .domain.errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    RechargeError,
    UnsupportedCapability,
)
from .domain.outcomes import DeliveryOutcome
from .domain.statuses import GOAL_STOPPED_STATUSES, TaskStatus, parse_task_status
from .fs_security import ensure_private_sqlite, is_sqlite_initialized, mark_sqlite_initialized
from .scheduler.dependencies import (
    DependencyCheckResult,
    DependencyKind,
    StepCondition,
    deserialize_conditions,
    detect_dependency_cycle,
    evaluate_conditions,
    serialize_conditions,
)
from .storage.database import has_store_or_legacy_file, open_recharge_db, recharge_db_path
from .storage.revisions import bump_revision

_NATIVE_QUEUE_BLOCKED_GOAL_STATUSES = GOAL_STOPPED_STATUSES | frozenset({TaskStatus.ERROR})

_log = logging.getLogger("recharge-ai-task.followup")
_SCHEMA_VERSION = 2
_FOLLOWUPS_STORE_TAG = "followups"

VALID_KINDS = frozenset({"message", "goal"})
VALID_TRIGGERS = frozenset({"after_turn", "after_goal"})
VALID_DELIVERY_MODES = frozenset({"native", "watched"})
VALID_STATUSES = frozenset({"queued", "dispatching", "native_queued", "sent", "failed", "uncertain"})
ACTIVE_STATUSES = frozenset({"queued", "dispatching", "native_queued"})
STOP_TRACKING_STATUSES = frozenset({"native_queued", "uncertain"})
DEFAULT_COOLDOWN_SECONDS = 15.0
DEFAULT_TRANSCRIPT_SETTLE_SECONDS = 5.0


@dataclass(frozen=True)
class QueueCapability:
    supported: bool
    native_messages: bool
    native_goals: bool
    supports_goal: bool
    summary: str
    reason: str = ""


@dataclass(frozen=True)
class FollowUpItem:
    id: str
    target_key: str
    provider: str
    kind: str
    trigger: str
    text: str
    delivery_mode: str
    position: int
    status: str
    native_id: str = ""
    detail: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    dispatched_at: float | None = None
    owner_pid: int | None = None
    owner_created_at: float | None = None
    idempotency_key: str = ""
    conditions: tuple[StepCondition, ...] = ()


@dataclass(frozen=True)
class DispatchOutcome:
    item: FollowUpItem
    status: str
    detail: str


def provider_queue_capability(target) -> QueueCapability:
    """Report verified follow-up queue support for a target."""
    from .provider_registry import get_provider_adapter
    if target is None:
        return QueueCapability(False, False, False, False, "", "Select a chat in Targets & actions to queue follow-ups.")
    if target.provider in TERMINAL_PROVIDERS:
        return QueueCapability(
            False, False, False, False, "",
            "Terminal-only providers do not expose dashboard chat status for follow-up queues.",
        )
    try:
        adapter = get_provider_adapter(target.provider)
    except UnsupportedCapability:
        return QueueCapability(False, False, False, False, "", "This target does not support follow-up queues.")
    caps = adapter.capabilities
    if target.kind == "window":
        return QueueCapability(
            False, False, False, False, "",
            "Window targets cannot verify when a chat finishes; choose the chat ID row instead.",
        )
    if target.kind == "new_chat" and not adapter.supports_followup_queue("new_chat"):
        return QueueCapability(
            False, False, False, False, "",
            "Queued follow-ups require a created chat ID; start the chat first and select its discovered session.",
        )
    if target.provider == "codex":
        return QueueCapability(
            True, caps.native_queue, False, caps.native_goals,
            "Codex native queue pushes follow-up messages while a turn is running (or right after Recharge starts one). Goals and after-goal items are dispatched by Recharge when the chat becomes idle.",
        )
    if target.provider == "antigravity":
        return QueueCapability(
            True, caps.native_queue, False, caps.native_goals,
            "Antigravity has no headless follow-up queue RPC. Recharge watches live session and /goal state while monitoring is on and sends the next item when ready.",
        )
    if target.provider in ("claude", "muse"):
        label = "Claude Code" if target.provider == "claude" else "Muse Code"
        return QueueCapability(
            True, caps.native_queue, False, caps.native_goals,
            f"{label} has no native follow-up queue or Goals API. Recharge watches session activity while monitoring is on and sends the next message once idle.",
        )
    if target.provider == "opencode":
        return QueueCapability(
            True, caps.native_queue, False, caps.native_goals,
            "OpenCode has no native follow-up queue or Goals. Recharge watches the saved session while monitoring is on and sends the next message once the chat is idle.",
        )
    if target.provider == "gemini":
        return QueueCapability(
            True, caps.native_queue, False, caps.native_goals,
            "Gemini CLI has no native follow-up queue or Goals. Recharge watches the saved session while monitoring is on and sends the next message once the chat is idle.",
        )
    return QueueCapability(False, False, False, False, "", "This target does not support follow-up queues.")


def _db_path() -> Path:
    return recharge_db_path()


def _store_exists() -> bool:
    return has_store_or_legacy_file(_db_path(), legacy_names=("followups.sqlite",))


def _db() -> sqlite3.Connection:
    return open_recharge_db(_db_path(), timeout=5.0)


def _row_to_item(row: sqlite3.Row) -> FollowUpItem:
    return FollowUpItem(
        id=row["id"],
        target_key=row["target_key"],
        provider=row["provider"],
        kind=row["kind"],
        trigger=row["trigger"],
        text=row["text"],
        delivery_mode=row["delivery_mode"],
        position=int(row["position"]),
        status=row["status"],
        native_id=row["native_id"] or "",
        detail=row["detail"] or "",
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        dispatched_at=float(row["dispatched_at"]) if row["dispatched_at"] is not None else None,
        owner_pid=int(row["owner_pid"]) if row["owner_pid"] is not None else None,
        owner_created_at=float(row["owner_created_at"]) if row["owner_created_at"] is not None else None,
        idempotency_key=row["idempotency_key"] or "" if "idempotency_key" in row.keys() else "",
        conditions=deserialize_conditions(row["conditions_json"]) if "conditions_json" in row.keys() and row["conditions_json"] else (),
    )


def _recover_dead_claims(db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT id, owner_pid, owner_created_at FROM followups WHERE status='dispatching'").fetchall()
    if not rows:
        return
    from .delivery_policy import UsageLedger
    now = time.time()
    recovered = False
    for row in rows:
        pid = row["owner_pid"]
        created_at = row["owner_created_at"]
        if not pid or not UsageLedger._owner_alive(int(pid), created_at):
            db.execute(
                "UPDATE followups SET status='uncertain', owner_pid=NULL, owner_created_at=NULL, updated_at=?, "
                "detail='Worker stopped while sending this queued item; inspect the chat before retrying' WHERE id=?",
                (now, row["id"]),
            )
            recovered = True
    if recovered:
        bump_revision("queue", conn=db)


def _normalize_fields(target, *, kind: str, text: str, trigger: str, delivery_mode: str):
    cap = provider_queue_capability(target)
    if not cap.supported:
        raise ValueError(cap.reason)
    if kind not in VALID_KINDS:
        raise ValueError(f"Unsupported follow-up kind: {kind}")
    if kind == "goal" and not cap.supports_goal:
        raise ValueError(f"{target.provider.title()} does not support queued Goals; choose Message instead.")
    if trigger not in VALID_TRIGGERS:
        raise ValueError(f"Unsupported follow-up trigger: {trigger}")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Follow-up text cannot be empty.")
    if "\0" in text:
        raise ValueError("Follow-up text cannot contain NUL characters.")
    if not cap.supports_goal and trigger == "after_goal":
        trigger = "after_turn"
    if delivery_mode == "auto":
        mode = "native" if (cap.native_messages and kind == "message" and trigger == "after_turn") else "watched"
    else:
        if delivery_mode not in VALID_DELIVERY_MODES:
            raise ValueError(f"Unsupported delivery mode: {delivery_mode}")
        if delivery_mode == "native" and not (cap.native_messages and kind == "message" and trigger == "after_turn"):
            mode = "watched"
        else:
            mode = delivery_mode
    return kind, text, trigger, mode


def list_followups(target_key: str | None = None, *, pending_only: bool = False) -> list[FollowUpItem]:
    if not _store_exists():
        return []
    with closing(_db()) as db, db:
        _recover_dead_claims(db)
        clauses = []
        params: list[object] = []
        if target_key is not None:
            clauses.append("target_key=?")
            params.append(target_key)
        if pending_only:
            clauses.append("status IN ('queued', 'dispatching', 'native_queued')")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = db.execute(
            f"SELECT * FROM followups{where} ORDER BY position ASC, created_at ASC",
            params,
        ).fetchall()
        return [_row_to_item(row) for row in rows]


def get_followup(item_id: str) -> FollowUpItem | None:
    if not _store_exists():
        return None
    with closing(_db()) as db, db:
        _recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        return _row_to_item(row) if row is not None else None


def pending_counts() -> dict[str, int]:
    """Return count of active (queued / dispatching / native_queued) items per target_key."""
    if not _store_exists():
        return {}
    with closing(_db()) as db, db:
        _recover_dead_claims(db)
        rows = db.execute(
            "SELECT target_key, COUNT(*) AS cnt FROM followups "
            "WHERE status IN ('queued', 'dispatching', 'native_queued') GROUP BY target_key"
        ).fetchall()
        return {row["target_key"]: int(row["cnt"]) for row in rows}


def pending_target_keys() -> set[str]:
    """Return target keys that have at least one queued item still needing monitoring."""
    if not _store_exists():
        return set()
    with closing(_db()) as db, db:
        _recover_dead_claims(db)
        rows = db.execute(
            "SELECT DISTINCT target_key FROM followups WHERE status IN ('queued', 'native_queued')"
        ).fetchall()
        return {row["target_key"] for row in rows}


def has_pending_followups(target_key: str) -> bool:
    if not _store_exists():
        return False
    with closing(_db()) as db, db:
        _recover_dead_claims(db)
        row = db.execute(
            "SELECT 1 FROM followups WHERE target_key=? AND status IN ('queued', 'native_queued') LIMIT 1",
            (target_key,),
        ).fetchone()
        return row is not None


def _normalize_conditions(conditions: Sequence[StepCondition] | None) -> tuple[StepCondition, ...]:
    if not conditions:
        return ()
    return tuple(
        c if isinstance(c, StepCondition) else StepCondition.from_dict(c)
        for c in conditions
    )


def _validate_no_cycles(db: sqlite3.Connection, item_id: str, conditions: tuple[StepCondition, ...]) -> None:
    depends_on = [
        str(c.depends_on_id)
        for c in conditions
        if c.kind is DependencyKind.FOLLOWUP_COMPLETED and c.depends_on_id is not None
    ]
    if not depends_on:
        return
    edges: dict[str, list[str]] = {}
    for row in db.execute("SELECT id, conditions_json FROM followups"):
        raw = row["conditions_json"] if "conditions_json" in row.keys() else ""
        if not raw:
            continue
        deps = [
            str(c.depends_on_id)
            for c in deserialize_conditions(raw)
            if c.kind is DependencyKind.FOLLOWUP_COMPLETED and c.depends_on_id is not None
        ]
        if deps:
            edges[str(row["id"])] = deps
    if detect_dependency_cycle(item_id, depends_on, edges):
        raise ValueError(f"Circular follow-up dependency detected for item {item_id}.")


def _check_item_conditions(item: FollowUpItem, target) -> DependencyCheckResult:
    if not item.conditions:
        return DependencyCheckResult(satisfied=True)
    return evaluate_conditions(
        item.conditions,
        followup_lookup=lambda dep_id: get_followup(str(dep_id)),
        target=target,
    )


def add_followup(
    target,
    *,
    kind: str = "message",
    text: str = "",
    trigger: str = "after_turn",
    delivery_mode: str = "auto",
    conditions: Sequence[StepCondition] | None = None,
) -> FollowUpItem:
    kind, text, trigger, mode = _normalize_fields(
        target, kind=kind, text=text, trigger=trigger, delivery_mode=delivery_mode
    )
    normalized_conditions = _normalize_conditions(conditions)
    conditions_json = serialize_conditions(normalized_conditions)
    now = time.time()
    item_id = str(uuid.uuid4())
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _validate_no_cycles(db, item_id, normalized_conditions)
        max_pos = db.execute(
            "SELECT COALESCE(MAX(position), -1) FROM followups WHERE target_key=?",
            (target.key,),
        ).fetchone()[0]
        pos = int(max_pos) + 1
        db.execute(
            """INSERT INTO followups
               (id, target_key, provider, kind, trigger, text, delivery_mode, position, status,
                native_id, detail, created_at, updated_at, dispatched_at, owner_pid, owner_created_at,
                conditions_json)
               VALUES (?,?,?,?,?,?,?,?,?,'','',?,?,NULL,NULL,NULL,?)""",
            (item_id, target.key, target.provider, kind, trigger, text, mode, pos, "queued", now, now, conditions_json),
        )
        bump_revision("queue", conn=db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        return _row_to_item(row)


def update_followup(
    item_id: str,
    target,
    *,
    kind: str | None = None,
    text: str | None = None,
    trigger: str | None = None,
    delivery_mode: str | None = None,
    conditions: Sequence[StepCondition] | None = None,
) -> FollowUpItem:
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise ValueError("Queued item no longer exists.")
        current = _row_to_item(row)
        if current.status not in {"queued", "failed"}:
            raise ValueError(f"Cannot edit an item with status '{current.status}'.")
        new_kind, new_text, new_trigger, new_mode = _normalize_fields(
            target,
            kind=current.kind if kind is None else kind,
            text=current.text if text is None else text,
            trigger=current.trigger if trigger is None else trigger,
            delivery_mode=current.delivery_mode if delivery_mode is None else delivery_mode,
        )
        new_conditions = current.conditions if conditions is None else _normalize_conditions(conditions)
        _validate_no_cycles(db, item_id, new_conditions)
        conditions_json = serialize_conditions(new_conditions)
        now = time.time()
        db.execute(
            "UPDATE followups SET kind=?, text=?, trigger=?, delivery_mode=?, conditions_json=?, updated_at=? WHERE id=?",
            (new_kind, new_text, new_trigger, new_mode, conditions_json, now, item_id),
        )
        bump_revision("queue", conn=db)
        updated = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        return _row_to_item(updated)


def requeue_followup(item_id: str) -> FollowUpItem:
    """Return a failed or uncertain item to the queued state after user inspection."""
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise ValueError("Queued item no longer exists.")
        if row["status"] not in {"failed", "uncertain"}:
            raise ValueError(f"Only failed or unconfirmed items can be requeued (current status: {row['status']}).")
        now = time.time()
        db.execute(
            "UPDATE followups SET status='queued', detail='', owner_pid=NULL, owner_created_at=NULL, updated_at=? WHERE id=?",
            (now, item_id),
        )
        bump_revision("queue", conn=db)
        updated = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        return _row_to_item(updated)


def move_followup(item_id: str, delta: int) -> bool:
    """Move a queued item up (delta < 0) or down (delta > 0) among queued items for the same target."""
    if not delta:
        return False
    step = -1 if delta < 0 else 1
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        if row is None or row["status"] != "queued":
            return False
        siblings = db.execute(
            "SELECT id, position FROM followups WHERE target_key=? AND status='queued' ORDER BY position ASC, created_at ASC",
            (row["target_key"],),
        ).fetchall()
        ids = [r["id"] for r in siblings]
        if item_id not in ids:
            return False
        idx = ids.index(item_id)
        swap_idx = idx + step
        if not (0 <= swap_idx < len(siblings)):
            return False
        pos_a, pos_b = siblings[idx]["position"], siblings[swap_idx]["position"]
        if pos_a == pos_b:
            for new_pos, r in enumerate(siblings):
                db.execute("UPDATE followups SET position=? WHERE id=?", (new_pos, r["id"]))
            pos_a, pos_b = idx, swap_idx
        now = time.time()
        db.execute("UPDATE followups SET position=?, updated_at=? WHERE id=?", (pos_b, now, siblings[idx]["id"]))
        db.execute("UPDATE followups SET position=?, updated_at=? WHERE id=?", (pos_a, now, siblings[swap_idx]["id"]))
        bump_revision("queue", conn=db)
        return True


def _remove_followup(
    item_id: str,
    *,
    allow_stop_tracking: bool = False,
    only_stop_tracking: bool = False,
) -> bool:
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _recover_dead_claims(db)
        row = db.execute("SELECT status, owner_pid FROM followups WHERE id=?", (item_id,)).fetchone()
        if row is None:
            return False
        status = row["status"]
        if status == "dispatching":
            if only_stop_tracking:
                return False
            raise RuntimeError("This queued item is currently being sent; wait for delivery to finish.")
        if only_stop_tracking:
            if status not in STOP_TRACKING_STATUSES:
                return False
        elif status in STOP_TRACKING_STATUSES and not allow_stop_tracking:
            return False
        db.execute("DELETE FROM followups WHERE id=?", (item_id,))
        bump_revision("queue", conn=db)
        return True


def delete_followup(item_id: str, *, allow_stop_tracking: bool = False) -> bool:
    return _remove_followup(item_id, allow_stop_tracking=allow_stop_tracking)


def stop_tracking_followup(item_id: str) -> bool:
    """Stop tracking a native_queued or uncertain item locally without remote cancellation."""
    return _remove_followup(item_id, allow_stop_tracking=True, only_stop_tracking=True)


def clear_finished(target_key: str) -> int:
    """Remove completed or failed follow-up history rows for one target."""
    if not _store_exists():
        return 0
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute(
            "DELETE FROM followups WHERE target_key=? AND status IN ('sent', 'failed')",
            (target_key,),
        )
        if cursor.rowcount > 0:
            bump_revision("queue", conn=db)
        return cursor.rowcount


def _item_lifecycle_state(item_or_status: FollowUpItem | str):
    from .scheduler.lifecycle import followup_status_to_lifecycle

    status = item_or_status.status if isinstance(item_or_status, FollowUpItem) else item_or_status
    return followup_status_to_lifecycle(status)


def _validate_followup_transition(current_status: str, next_status: str):
    from .scheduler.lifecycle import followup_status_to_lifecycle, validate_transition

    return validate_transition(
        followup_status_to_lifecycle(current_status),
        followup_status_to_lifecycle(next_status),
    )


def _claim_item(item_id: str) -> FollowUpItem | None:
    from .delivery_policy import current_process_identity
    from .domain.errors import DeliveryUncertain, SessionBusy
    from .storage.idempotency import IdempotencyAlreadySatisfied, IdempotencyStore, make_operation_key

    identity = current_process_identity()
    now = time.time()
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        if row is None or row["status"] != "queued" or row["owner_pid"] is not None:
            return None
        _validate_followup_transition(row["status"], "dispatching")
        idem_key = row["idempotency_key"] or ""
        op_key = make_operation_key(
            provider=row["provider"],
            profile="",
            session_key=row["target_key"],
            recovery_cycle=f"followup:{item_id}",
            action=f"followup_{row['kind']}",
            operation_uuid=item_id,
        )
        if not idem_key:
            idem_key = op_key.idempotency_key
        db.execute(
            "UPDATE followups SET status='dispatching', owner_pid=?, owner_created_at=?, "
            "idempotency_key=?, updated_at=? WHERE id=?",
            (identity.pid, identity.created_at, idem_key, now, item_id),
        )
        bump_revision("queue", conn=db)
        claimed = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        item = _row_to_item(claimed)

    store = IdempotencyStore(_db_path())
    try:
        # Scope idempotency per follow-up item so an uncertain earlier item cannot be
        # re-claimed while independent queued items remain dispatchable.
        store.reserve(op_key, native_request_id=item.native_id, check_session_uncertain=False)
        store.mark_dispatched(idem_key, native_request_id=item.native_id)
    except (SessionBusy, DeliveryUncertain, IdempotencyAlreadySatisfied):
        # Revert claim back to queued if blocked before external dispatch.
        with closing(_db()) as db, db:
            db.execute(
                "UPDATE followups SET status='queued', owner_pid=NULL, owner_created_at=NULL, updated_at=? "
                "WHERE id=? AND owner_pid=?",
                (time.time(), item_id, identity.pid),
            )
            bump_revision("queue", conn=db)
        return None
    return item


def _finish_item(
    item_id: str,
    *,
    status: str,
    detail: str = "",
    native_id: str | None = None,
    delivery_mode: str | None = None,
    dispatched: bool = False,
) -> FollowUpItem:
    from .storage.idempotency import IdempotencyStore

    now = time.time()
    with closing(_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        fields = ["status=?", "detail=?", "owner_pid=NULL", "owner_created_at=NULL", "updated_at=?"]
        values: list[object] = [status, detail[:4000], now]
        if native_id is not None:
            fields.append("native_id=?")
            values.append(native_id)
        if delivery_mode is not None:
            fields.append("delivery_mode=?")
            values.append(delivery_mode)
        if dispatched:
            fields.append("dispatched_at=?")
            values.append(now)
        values.append(item_id)
        db.execute(f"UPDATE followups SET {', '.join(fields)} WHERE id=?", values)
        bump_revision("queue", conn=db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        item = _row_to_item(row)

    if item.idempotency_key:
        outcome = (
            DeliveryOutcome.ACCEPTED
            if status in {"sent", "native_queued"}
            else DeliveryOutcome.UNCERTAIN
            if status == "uncertain"
            else DeliveryOutcome.PERMANENTLY_REJECTED
            if status == "failed"
            else DeliveryOutcome.CANCELLED
        )
        try:
            IdempotencyStore(_db_path()).mark_outcome(
                item.idempotency_key,
                outcome,
                native_request_id=native_id or "",
                detail=detail,
            )
        except ValueError:
            pass
    return item


def _last_dispatched_at(target_key: str) -> float | None:
    if not _store_exists():
        return None
    with closing(_db()) as db:
        row = db.execute(
            "SELECT MAX(dispatched_at) FROM followups WHERE target_key=? AND status IN ('sent', 'uncertain')",
            (target_key,),
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None


def _is_method_unsupported(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(token in text for token in (
        "method not found",
        "unknown method",
        "experimentalapi",
        "experimental api",
        "not implemented",
        "unsupported",
    ))


def _resolve_live_target(target):
    """Hydrate a queued new_chat target; return None if it has not started yet."""
    if target.new_chat is None:
        return target
    from .queued_chats import hydrate, snapshot
    row = snapshot(target.key)
    if not row or row.get("phase") != "started":
        return None
    hydrated = hydrate(target)
    if hydrated.kind == "new_chat":
        return None
    return hydrated


def _codex_live_state(target):
    """Read live Codex desktop task/goal state without opening unloaded chats."""
    from .target_delivery import _desktop_connection
    with _desktop_connection(target) as desktop:
        try:
            owner = desktop.owner(target.id)
        except RuntimeError as exc:
            if str(exc) == "no-client-found":
                return {"task": {"type": "notLoaded"}, "goal": None, "goal_current": False, "owner": None}
            raise
        snapshot = desktop.status_snapshot(target.id, owner)
        snapshot["owner"] = owner
        return snapshot


def _codex_native_queue_ids(target) -> set[str] | None:
    """Return IDs currently sitting in Codex's native queue, or None if unavailable."""
    from .goal_control import NativeGoals
    try:
        with NativeGoals(target.instance, experimental=True) as goals:
            response = goals.server.call("thread/queue/list", {"threadId": target.id})
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        _log.debug("Could not read Codex native queue for %s: %s", target.id, exc)
        return None
    if not isinstance(response, dict):
        return None
    entries = response.get("data")
    if not isinstance(entries, list):
        return None
    return {
        str(entry["id"])
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]
    }


def _reconcile_codex_native_items(target, task_type: str) -> bool:
    """Sync native_queued rows against Codex's queue; return True if any are still pending in Codex."""
    items = [i for i in list_followups(target.key) if i.status == "native_queued"]
    if not items:
        return False
    live_ids = _codex_native_queue_ids(target)
    if live_ids is None:
        # Cannot confirm Codex's queue drained; hold subsequent watched items safely.
        return True
    still_queued = False
    for item in items:
        if item.native_id and item.native_id in live_ids:
            still_queued = True
        elif parse_task_status(task_type) in {TaskStatus.IDLE, TaskStatus.NOT_LOADED}:
            _finish_item(item.id, status="sent", detail="Completed via Codex native queue")
        else:
            still_queued = True
    return still_queued


def push_codex_native_queue(
    target,
    item: FollowUpItem,
    *,
    source: str = "automatic",
    require_active: bool = True,
    fallback_on_unsupported: bool = True,
) -> DispatchOutcome:
    """Push one Codex follow-up message into Codex's native thread queue.

    Codex 0.174.0 automatically pops and starts `thread/queue/add` submissions
    when a thread is idle. `require_active=True` prevents premature starts.
    """
    from .goal_control import NativeGoals
    live = _resolve_live_target(target)
    if live is None or live.provider != "codex" or live.kind != "thread":
        return DispatchOutcome(item, "skipped", "Codex thread is not created yet.")
    if item.kind != "message" or item.trigger != "after_turn":
        return DispatchOutcome(item, "skipped", "Codex native queue supports after-turn messages only.")

    if item.conditions:
        dep_check = _check_item_conditions(item, live)
        if not dep_check.satisfied:
            if dep_check.terminal_failure:
                updated = _finish_item(item.id, status="failed", detail=dep_check.detail)
                record_activity(live, source, "native_queue", "failed", append_status(dep_check.detail, live), item.text)
                return DispatchOutcome(updated, "failed", dep_check.detail)
            return DispatchOutcome(item, "skipped", dep_check.detail)

    if require_active:
        try:
            snap = _codex_live_state(live)
        except (OSError, ValueError, RuntimeError) as exc:
            return DispatchOutcome(item, "skipped", f"Codex live state unavailable: {exc}")
        task_type = (snap.get("task") or {}).get("type")
        goal_state = snap.get("goal") if snap.get("goal_current", True) else None
        if parse_task_status(task_type) != TaskStatus.ACTIVE:
            return DispatchOutcome(
                item, "skipped",
                "Codex chat is idle; pushing to Codex's native queue while idle would start it immediately.",
            )
        if goal_state is not None and parse_task_status(goal_state) in _NATIVE_QUEUE_BLOCKED_GOAL_STATUSES:
            return DispatchOutcome(item, "skipped", f"Codex goal is {goal_state}; waiting before native queue push.")

    from .scheduler.execution_gate import BlockReason, ExecutionContext, evaluate_execution_gate
    gate = evaluate_execution_gate(
        ExecutionContext(
            target=live,
            action="followup",
            manual=(source == "manual"),
        )
    )
    blocking = tuple(r for r in gate.reasons if r is not BlockReason.SESSION_BUSY)
    if blocking:
        return DispatchOutcome(item, "skipped", gate.detail)

    claimed = _claim_item(item.id)
    if claimed is None:
        return DispatchOutcome(item, "skipped", "Queued item is already being handled.")

    record_activity(live, source, "native_queue", "attempting", "Pushing queued message to Codex native queue", claimed.text)
    try:
        with NativeGoals(live.instance, experimental=True) as goals:
            response = goals.server.call("thread/queue/add", {
                "threadId": live.id,
                "clientUserMessageId": claimed.id,
                "input": [{"type": "text", "text": claimed.text, "text_elements": []}],
            })
        submission = response.get("queuedSubmission") if isinstance(response, dict) else None
        sub_id = submission.get("id") if isinstance(submission, dict) else None
        if not isinstance(sub_id, str) or not sub_id:
            raise DeliveryUncertain("Codex did not return a queued submission ID; inspect the chat before retrying")
        detail = f"Queued natively in Codex ({sub_id})"
        updated = _finish_item(claimed.id, status="native_queued", native_id=sub_id, detail=detail, delivery_mode="native")
        record_activity(live, source, "native_queue", "accepted", append_status(detail, live), claimed.text)
        return DispatchOutcome(updated, "native_queued", detail)
    except DeliveryUncertain as exc:
        detail = str(exc)
        updated = _finish_item(claimed.id, status="uncertain", detail=detail)
        record_activity(live, source, "native_queue", "uncertain", append_status(detail, live), claimed.text)
        return DispatchOutcome(updated, "uncertain", detail)
    except (UnsupportedCapability, RechargeError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        if fallback_on_unsupported and (
            isinstance(exc, UnsupportedCapability)
            or _is_method_unsupported(exc)
            or "shared daemon unavailable" in str(exc).lower()
        ):
            detail = "Codex native queue unavailable; watching chat status instead"
            updated = _finish_item(claimed.id, status="queued", detail=detail, delivery_mode="watched")
            record_activity(live, source, "native_queue", "skipped", append_status(detail, live), claimed.text)
            return DispatchOutcome(updated, "fallback", detail)
        detail = str(exc)
        _log.debug("Codex native queue push failed for %s: %s", live.id, detail)
        updated = _finish_item(claimed.id, status="failed", detail=detail)
        record_activity(live, source, "native_queue", "failed", append_status(detail, live), claimed.text)
        return DispatchOutcome(updated, "failed", detail)


def push_ready_native_followups(target, *, source: str = "automatic", require_active: bool = False) -> list[DispatchOutcome]:
    """Push consecutive head native-queue messages for a Codex thread immediately after a turn starts."""
    live = _resolve_live_target(target)
    if live is None or live.provider != "codex" or live.kind != "thread":
        return []
    outcomes = []
    for item in list_followups(target.key):
        if item.status in {"sent", "native_queued"}:
            continue
        if item.status != "queued":
            break
        if item.kind != "message" or item.trigger != "after_turn" or item.delivery_mode != "native":
            break
        outcome = push_codex_native_queue(live, item, source=source, require_active=require_active)
        outcomes.append(outcome)
        if outcome.status != "native_queued":
            break
    return outcomes


def _dispatch_codex_watched(live, item: FollowUpItem, *, source: str = "automatic") -> DispatchOutcome:
    from .goal_control import NativeGoals
    from .scheduler.execution_gate import ExecutionContext, evaluate_execution_gate
    from .target_delivery import _send_thread, recover_target

    gate = evaluate_execution_gate(
        ExecutionContext(target=live, action="followup", manual=(source == "manual"))
    )
    if not gate.allowed:
        return DispatchOutcome(item, "skipped", gate.detail)

    action = "followup_goal" if item.kind == "goal" else "followup_prompt"
    if item.conditions:
        dep_check = _check_item_conditions(item, live)
        if not dep_check.satisfied:
            if dep_check.terminal_failure:
                updated = _finish_item(item.id, status="failed", detail=dep_check.detail)
                record_activity(live, source, action, "failed", append_status(dep_check.detail, live), item.text)
                return DispatchOutcome(updated, "failed", dep_check.detail)
            return DispatchOutcome(item, "skipped", dep_check.detail)
    claimed = _claim_item(item.id)
    if claimed is None:
        return DispatchOutcome(item, "skipped", "Queued item is already being handled.")
    record_activity(live, source, action, "attempting", f"Sending queued {item.kind}", claimed.text)
    try:
        if claimed.kind == "message":
            updated_target = _send_thread(live, claimed.text, manual=True)
            detail = "Queued message accepted by Codex"
            updated = _finish_item(claimed.id, status="sent", detail=detail, dispatched=True)
            record_activity(updated_target or live, source, action, "accepted", append_status(detail, updated_target or live), claimed.text)
            return DispatchOutcome(updated, "sent", detail)
        with NativeGoals(live.instance, experimental=True) as goals:
            existing = goals.get(live.id)
            if existing is not None and parse_task_status(existing.get("status")) != TaskStatus.COMPLETED:
                detail = f"Skipped — chat already has a {existing.get('status')} goal"
                updated = _finish_item(claimed.id, status="queued", detail=detail)
                record_activity(live, source, action, "skipped", append_status(detail, live), claimed.text)
                return DispatchOutcome(updated, "skipped", detail)
            goals.server.call("thread/goal/set", {
                "threadId": live.id,
                "objective": claimed.text,
                "status": "paused",
                "origin": "user",
            })
            saved_goal = goals.get(live.id)
            if (saved_goal is None or saved_goal.get("objective") != claimed.text
                    or parse_task_status(saved_goal.get("status")) != TaskStatus.PAUSED):
                raise DeliveryUncertain("Codex did not confirm the queued goal before activation; inspect this chat")
        result = recover_target(live, "", manual=True, require_goal=True, send_prompt=False)
        if result.outcome != DeliveryOutcome.ACCEPTED:
            if result.outcome == DeliveryOutcome.UNCERTAIN:
                raise DeliveryUncertain(result.detail)
            if result.outcome == DeliveryOutcome.PERMANENTLY_REJECTED:
                raise DefinitiveRejection(result.detail)
            raise RuntimeError(result.detail)
        detail = f"Queued goal activated; {result.detail}"
        updated = _finish_item(claimed.id, status="sent", detail=detail, dispatched=True)
        record_activity(result.target, source, action, "verified", append_status(detail, result.target), claimed.text)
        return DispatchOutcome(updated, "sent", detail)
    except DeliveryUncertain as exc:
        detail = str(exc)
        updated = _finish_item(claimed.id, status="uncertain", detail=detail, dispatched=True)
        record_activity(live, source, action, "uncertain", append_status(detail, live), claimed.text)
        return DispatchOutcome(updated, "uncertain", detail)
    except (RechargeError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        detail = str(exc)
        _log.debug("Codex follow-up dispatch failed for %s: %s", live.id, detail)
        updated = _finish_item(claimed.id, status="failed", detail=detail)
        record_activity(live, source, action, "failed", append_status(detail, live), claimed.text)
        return DispatchOutcome(updated, "failed", detail)


def _dispatch_session_watched(
    live,
    item: FollowUpItem,
    *,
    source: str = "automatic",
    enter_presses: int = 1,
    key_delay: float = 0.12,
) -> DispatchOutcome:
    from .scheduler.execution_gate import ExecutionContext, evaluate_execution_gate
    from .session_delivery import continue_session

    gate = evaluate_execution_gate(
        ExecutionContext(target=live, action="followup", manual=(source == "manual"))
    )
    if not gate.allowed:
        return DispatchOutcome(item, "skipped", gate.detail)

    action = "followup_goal" if item.kind == "goal" else "followup_prompt"
    if item.conditions:
        dep_check = _check_item_conditions(item, live)
        if not dep_check.satisfied:
            if dep_check.terminal_failure:
                updated = _finish_item(item.id, status="failed", detail=dep_check.detail)
                record_activity(live, source, action, "failed", append_status(dep_check.detail, live), item.text)
                return DispatchOutcome(updated, "failed", dep_check.detail)
            return DispatchOutcome(item, "skipped", dep_check.detail)
    claimed = _claim_item(item.id)
    if claimed is None:
        return DispatchOutcome(item, "skipped", "Queued item is already being handled.")
    prompt_text = claimed.text
    if claimed.kind == "goal" and live.provider == "antigravity":
        if not prompt_text.lstrip().startswith("/goal"):
            prompt_text = f"/goal {prompt_text.strip()}"
    record_activity(live, source, action, "attempting", f"Sending queued {item.kind}", prompt_text)
    try:
        detail = continue_session(
            live,
            prompt_text,
            manual=True,
            enter_presses=enter_presses,
            key_delay=key_delay,
        )
        updated = _finish_item(claimed.id, status="sent", detail=detail, dispatched=True)
        record_activity(live, source, action, "verified", append_status(detail, live), prompt_text)
        return DispatchOutcome(updated, "sent", detail)
    except DeliveryUncertain as exc:
        detail = str(exc)
        updated = _finish_item(claimed.id, status="uncertain", detail=detail, dispatched=True)
        record_activity(live, source, action, "uncertain", append_status(detail, live), prompt_text)
        return DispatchOutcome(updated, "uncertain", detail)
    except (RechargeError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        detail = str(exc)
        _log.debug("Session follow-up dispatch failed for %s: %s", live.id, detail)
        updated = _finish_item(claimed.id, status="failed", detail=detail)
        record_activity(live, source, action, "failed", append_status(detail, live), prompt_text)
        return DispatchOutcome(updated, "failed", detail)


def _process_codex_target(target, live, head: FollowUpItem, *, cooldown_seconds: float, now: float) -> list[DispatchOutcome]:
    from .goal_control import NativeGoals
    try:
        snap = _codex_live_state(live)
    except (OSError, ValueError, RuntimeError) as exc:
        _log.debug("Skipping Codex follow-up check for %s: %s", live.id, exc)
        return []
    task = snap.get("task") or {}
    task_type = task.get("type")
    parsed_task_type = parse_task_status(task_type)
    if parsed_task_type not in {TaskStatus.ACTIVE, TaskStatus.IDLE, TaskStatus.NOT_LOADED}:
        return []
    native_busy = _reconcile_codex_native_items(live, task_type)

    # While Codex is actively running, push any eligible native head messages immediately.
    if parsed_task_type == TaskStatus.ACTIVE:
        if head.kind == "message" and head.trigger == "after_turn" and head.delivery_mode == "native":
            goal_state = snap.get("goal") if snap.get("goal_current", True) else None
            if goal_state is None or parse_task_status(goal_state) not in _NATIVE_QUEUE_BLOCKED_GOAL_STATUSES:
                return push_ready_native_followups(live, source="automatic", require_active=False)
        return []

    # Chat is idle or not loaded: wait if earlier native items are still queued in Codex.
    if native_busy:
        return []
    last_sent = _last_dispatched_at(target.key)
    if last_sent is not None and now - last_sent < cooldown_seconds:
        return []

    persisted_goal = None
    try:
        with NativeGoals(live.instance) as goals:
            persisted_goal = goals.get(live.id)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        _log.debug("Could not read persisted Codex goal for %s: %s", live.id, exc)
        # If the daemon is unreachable and the item requires goal verification, wait safely.
        if head.trigger == "after_goal" or head.kind == "goal":
            return []

    goal_status = persisted_goal.get("status") if isinstance(persisted_goal, dict) else (
        snap.get("goal") if snap.get("goal_current", True) else None
    )
    parsed_goal = parse_task_status(goal_status) if goal_status is not None else None
    if parsed_goal in {TaskStatus.STOPPED_BY_QUOTA, TaskStatus.ERROR}:
        return []
    if head.trigger == "after_goal" or head.kind == "goal":
        if parsed_goal is not None and parsed_goal != TaskStatus.COMPLETED:
            return []
    elif parsed_goal == TaskStatus.ACTIVE:
        # An active goal is still coordinating its loop; wait unless user chose after_turn with no active goal.
        return []

    return [_dispatch_codex_watched(live, head, source="automatic")]


def _process_session_target(
    target,
    live,
    head: FollowUpItem,
    *,
    cooldown_seconds: float,
    settle_seconds: float,
    now: float,
    enter_presses: int,
    key_delay: float,
) -> list[DispatchOutcome]:
    from .session_catalog import validate_session
    from .session_delivery import active_session

    last_sent = _last_dispatched_at(target.key)
    if last_sent is not None and now - last_sent < cooldown_seconds:
        return []
    try:
        fresh = validate_session(live)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        _log.debug("Skipping follow-up check for %s: %s", live.id, exc)
        return []
    try:
        if active_session(fresh):
            return []
    except (OSError, ValueError, RuntimeError) as exc:
        _log.debug("Cannot verify live process for %s: %s", live.id, exc)
        return []

    parsed_task = parse_task_status(fresh.task_status)
    parsed_goal = parse_task_status(fresh.goal_status)
    if fresh.provider == "antigravity":
        if parsed_task not in {TaskStatus.IDLE, TaskStatus.SAVED}:
            return []
        if parsed_goal in {TaskStatus.STOPPED_BY_QUOTA, TaskStatus.ERROR, TaskStatus.UNAVAILABLE}:
            return []
        if head.trigger == "after_goal" or head.kind == "goal":
            if parsed_goal not in {TaskStatus.COMPLETED, TaskStatus.NO_GOAL}:
                return []
        elif parsed_goal == TaskStatus.ACTIVE:
            return []
    elif fresh.provider in ("opencode", "gemini"):
        if parsed_task not in {TaskStatus.IDLE, TaskStatus.SAVED}:
            return []
        # Settle on this session's own last activity, never a shared store's
        # mtime (opencode.db changes for every session).
        if fresh.last_active_at is None or now - fresh.last_active_at < settle_seconds:
            return []
    else:
        if fresh.status == "Open in Claude Code":
            return []
        try:
            mtime = Path(fresh.endpoint).stat().st_mtime
        except OSError:
            return []
        if now - mtime < settle_seconds:
            return []

    return [_dispatch_session_watched(
        fresh, head, source="automatic", enter_presses=enter_presses, key_delay=key_delay,
    )]


def process_followups(
    targets,
    *,
    provider: str | None = None,
    current_profile: str | Path | None = None,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    settle_seconds: float = DEFAULT_TRANSCRIPT_SETTLE_SECONDS,
    enter_presses: int = 1,
    key_delay: float = 0.12,
    stop=None,
) -> list[DispatchOutcome]:
    """Check monitored targets with queued follow-ups and dispatch at most one ready item per chat."""
    from .session_catalog import quota_profile_matches

    if not _store_exists():
        return []
    outcomes: list[DispatchOutcome] = []
    now = time.time()
    seen: set[str] = set()
    for target in targets:
        if stop is not None and stop.is_set():
            break
        if provider is not None and target.provider != provider:
            continue
        if target.key in seen:
            continue
        seen.add(target.key)
        items = list_followups(target.key)
        if not items:
            continue
        if any(i.status == "dispatching" for i in items):
            continue
        head = next((i for i in items if i.status == "queued"), None)
        if head is None:
            # Even with no further queued items, reconcile native_queued status on Codex.
            if target.provider == "codex" and any(i.status == "native_queued" for i in items):
                live = _resolve_live_target(target)
                if live is not None and live.kind == "thread":
                    try:
                        snap = _codex_live_state(live)
                        _reconcile_codex_native_items(live, (snap.get("task") or {}).get("type", ""))
                    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                        _log.debug("Could not reconcile Codex native queue for %s: %s", live.id, exc)
            continue
        # Stop processing a chat's queue if an earlier item is unconfirmed or failed,
        # preserving strict user-specified FIFO order until the user resolves it.
        if any(i.status in {"failed", "uncertain"} and i.position < head.position for i in items):
            continue
        live = _resolve_live_target(target)
        if live is None:
            continue
        matches_profile = (
            quota_profile_matches(live, current_profile=current_profile)
            if current_profile is not None and str(current_profile).strip()
            else quota_profile_matches(live)
        )
        if not matches_profile:
            detail = "This saved chat belongs to another provider profile; its quota was not checked. Restore that profile or choose a currently discovered chat."
            updated = _finish_item(head.id, status="failed", detail=detail)
            action = "followup_goal" if head.kind == "goal" else "followup_prompt"
            record_activity(live, "automatic", action, "failed", append_status(detail, live), head.text)
            outcomes.append(DispatchOutcome(updated, "failed", detail))
            continue
        if live.provider == "codex" and live.kind == "thread":
            res = _process_codex_target(target, live, head, cooldown_seconds=cooldown_seconds, now=now)
            outcomes.extend(res)
            if res and res[-1].status == "sent" and res[-1].item.kind == "message":
                outcomes.extend(push_ready_native_followups(live, source="automatic", require_active=False))
        elif live.kind == "session" and live.provider in ("antigravity", "claude", "muse", "opencode", "gemini"):
            outcomes.extend(_process_session_target(
                target, live, head,
                cooldown_seconds=cooldown_seconds,
                settle_seconds=settle_seconds,
                now=now,
                enter_presses=enter_presses,
                key_delay=key_delay,
            ))
    return outcomes
