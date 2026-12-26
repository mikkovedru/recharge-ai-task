"""Data models, validation, and SQLite persistence for durable follow-up queues."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time
import uuid

from .config import TERMINAL_PROVIDERS
from .domain.errors import UnsupportedCapability
from .domain.outcomes import DeliveryOutcome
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

_SCHEMA_VERSION = 2
_FOLLOWUPS_STORE_TAG = "followups"

VALID_KINDS = frozenset({"message", "goal"})
VALID_TRIGGERS = frozenset({"after_turn", "after_goal"})
VALID_DELIVERY_MODES = frozenset({"native", "watched"})
VALID_STATUSES = frozenset({"queued", "dispatching", "native_queued", "sent", "failed", "uncertain"})
ACTIVE_STATUSES = frozenset({"queued", "dispatching", "native_queued"})
STOP_TRACKING_STATUSES = frozenset({"native_queued", "uncertain"})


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


def db_path() -> Path:
    return recharge_db_path()


def store_exists() -> bool:
    return has_store_or_legacy_file(db_path(), legacy_names=("followups.sqlite",))


def open_db() -> sqlite3.Connection:
    return open_recharge_db(db_path(), timeout=5.0)


def row_to_item(row: sqlite3.Row) -> FollowUpItem:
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


def recover_dead_claims(db: sqlite3.Connection) -> None:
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


def normalize_fields(target, *, kind: str, text: str, trigger: str, delivery_mode: str):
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


def normalize_conditions(conditions: Sequence[StepCondition] | None) -> tuple[StepCondition, ...]:
    if not conditions:
        return ()
    return tuple(
        c if isinstance(c, StepCondition) else StepCondition.from_dict(c)
        for c in conditions
    )


def validate_no_cycles(db: sqlite3.Connection, item_id: str, conditions: tuple[StepCondition, ...]) -> None:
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


def check_item_conditions(item: FollowUpItem, target) -> DependencyCheckResult:
    if not item.conditions:
        return DependencyCheckResult(satisfied=True)
    return evaluate_conditions(
        item.conditions,
        followup_lookup=lambda dep_id: get_followup(str(dep_id)),
        target=target,
    )


def list_followups(target_key: str | None = None, *, pending_only: bool = False) -> list[FollowUpItem]:
    if not store_exists():
        return []
    with closing(open_db()) as db, db:
        recover_dead_claims(db)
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
        return [row_to_item(row) for row in rows]


def get_followup(item_id: str) -> FollowUpItem | None:
    if not store_exists():
        return None
    with closing(open_db()) as db, db:
        recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        return row_to_item(row) if row is not None else None


def pending_counts() -> dict[str, int]:
    """Return count of active (queued / dispatching / native_queued) items per target_key."""
    if not store_exists():
        return {}
    with closing(open_db()) as db, db:
        recover_dead_claims(db)
        rows = db.execute(
            "SELECT target_key, COUNT(*) AS cnt FROM followups "
            "WHERE status IN ('queued', 'dispatching', 'native_queued') GROUP BY target_key"
        ).fetchall()
        return {row["target_key"]: int(row["cnt"]) for row in rows}


def pending_target_keys() -> set[str]:
    """Return target keys that have at least one queued item still needing monitoring."""
    if not store_exists():
        return set()
    with closing(open_db()) as db, db:
        recover_dead_claims(db)
        rows = db.execute(
            "SELECT DISTINCT target_key FROM followups WHERE status IN ('queued', 'native_queued')"
        ).fetchall()
        return {row["target_key"] for row in rows}


def has_pending_followups(target_key: str) -> bool:
    if not store_exists():
        return False
    with closing(open_db()) as db, db:
        recover_dead_claims(db)
        row = db.execute(
            "SELECT 1 FROM followups WHERE target_key=? AND status IN ('queued', 'native_queued') LIMIT 1",
            (target_key,),
        ).fetchone()
        return row is not None


def add_followup(
    target,
    *,
    kind: str = "message",
    text: str = "",
    trigger: str = "after_turn",
    delivery_mode: str = "auto",
    conditions: Sequence[StepCondition] | None = None,
) -> FollowUpItem:
    kind, text, trigger, mode = normalize_fields(
        target, kind=kind, text=text, trigger=trigger, delivery_mode=delivery_mode
    )
    normalized_conditions = normalize_conditions(conditions)
    conditions_json = serialize_conditions(normalized_conditions)
    now = time.time()
    item_id = str(uuid.uuid4())
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        validate_no_cycles(db, item_id, normalized_conditions)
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
        return row_to_item(row)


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
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise ValueError("Queued item no longer exists.")
        current = row_to_item(row)
        if current.status not in {"queued", "failed"}:
            raise ValueError(f"Cannot edit an item with status '{current.status}'.")
        new_kind, new_text, new_trigger, new_mode = normalize_fields(
            target,
            kind=current.kind if kind is None else kind,
            text=current.text if text is None else text,
            trigger=current.trigger if trigger is None else trigger,
            delivery_mode=current.delivery_mode if delivery_mode is None else delivery_mode,
        )
        new_conditions = current.conditions if conditions is None else normalize_conditions(conditions)
        validate_no_cycles(db, item_id, new_conditions)
        conditions_json = serialize_conditions(new_conditions)
        now = time.time()
        db.execute(
            "UPDATE followups SET kind=?, text=?, trigger=?, delivery_mode=?, conditions_json=?, updated_at=? WHERE id=?",
            (new_kind, new_text, new_trigger, new_mode, conditions_json, now, item_id),
        )
        bump_revision("queue", conn=db)
        updated = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        return row_to_item(updated)


def requeue_followup(item_id: str) -> FollowUpItem:
    """Return a failed or uncertain item to the queued state after user inspection."""
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recover_dead_claims(db)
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
        return row_to_item(updated)


def move_followup(item_id: str, delta: int) -> bool:
    """Move a queued item up (delta < 0) or down (delta > 0) among queued items for the same target."""
    if not delta:
        return False
    step = -1 if delta < 0 else 1
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recover_dead_claims(db)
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


def remove_followup(
    item_id: str,
    *,
    allow_stop_tracking: bool = False,
    only_stop_tracking: bool = False,
) -> bool:
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recover_dead_claims(db)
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
    return remove_followup(item_id, allow_stop_tracking=allow_stop_tracking)


def stop_tracking_followup(item_id: str) -> bool:
    """Stop tracking a native_queued or uncertain item locally without remote cancellation."""
    return remove_followup(item_id, allow_stop_tracking=True, only_stop_tracking=True)


def clear_finished(target_key: str) -> int:
    """Remove completed or failed follow-up history rows for one target."""
    if not store_exists():
        return 0
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute(
            "DELETE FROM followups WHERE target_key=? AND status IN ('sent', 'failed')",
            (target_key,),
        )
        if cursor.rowcount > 0:
            bump_revision("queue", conn=db)
        return cursor.rowcount


def clear_target_queue(target_key: str, *, allow_stop_tracking: bool = False) -> int:
    """Remove unfinished local entries before a target leaves the action list."""
    if not store_exists():
        return 0
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recover_dead_claims(db)
        statuses = {row[0] for row in db.execute(
            "SELECT status FROM followups WHERE target_key=? AND status!='sent'", (target_key,))}
        if "dispatching" in statuses:
            raise RuntimeError("A queued item is currently being sent; wait for delivery to finish before removing this target.")
        if statuses & STOP_TRACKING_STATUSES and not allow_stop_tracking:
            raise RuntimeError("Submitted or unconfirmed queued items require Stop tracking confirmation before removing this target.")
        cursor = db.execute("DELETE FROM followups WHERE target_key=? AND status!='sent'", (target_key,))
        if cursor.rowcount:
            bump_revision("queue", conn=db)
        return cursor.rowcount


def item_lifecycle_state(item_or_status: FollowUpItem | str):
    from .scheduler.lifecycle import followup_status_to_lifecycle

    status = item_or_status.status if isinstance(item_or_status, FollowUpItem) else item_or_status
    return followup_status_to_lifecycle(status)


def validate_followup_transition(current_status: str, next_status: str):
    from .scheduler.lifecycle import followup_status_to_lifecycle, validate_transition

    return validate_transition(
        followup_status_to_lifecycle(current_status),
        followup_status_to_lifecycle(next_status),
    )


def claim_item(item_id: str) -> FollowUpItem | None:
    from .delivery_policy import current_process_identity
    from .domain.errors import DeliveryUncertain, SessionBusy
    from .storage.idempotency import IdempotencyAlreadySatisfied, IdempotencyStore, make_operation_key

    identity = current_process_identity()
    now = time.time()
    with closing(open_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recover_dead_claims(db)
        row = db.execute("SELECT * FROM followups WHERE id=?", (item_id,)).fetchone()
        if row is None or row["status"] != "queued" or row["owner_pid"] is not None:
            return None
        validate_followup_transition(row["status"], "dispatching")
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
        item = row_to_item(claimed)

    store = IdempotencyStore(db_path())
    try:
        # Scope idempotency per follow-up item so an uncertain earlier item cannot be
        # re-claimed while independent queued items remain dispatchable.
        store.reserve(op_key, native_request_id=item.native_id, check_session_uncertain=False)
        store.mark_dispatched(idem_key, native_request_id=item.native_id)
    except (SessionBusy, DeliveryUncertain, IdempotencyAlreadySatisfied):
        # Revert claim back to queued if blocked before external dispatch.
        with closing(open_db()) as db, db:
            db.execute(
                "UPDATE followups SET status='queued', owner_pid=NULL, owner_created_at=NULL, updated_at=? "
                "WHERE id=? AND owner_pid=?",
                (time.time(), item_id, identity.pid),
            )
            bump_revision("queue", conn=db)
        return None
    return item


def finish_item(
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
    with closing(open_db()) as db, db:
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
        item = row_to_item(row)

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
            IdempotencyStore(db_path()).mark_outcome(
                item.idempotency_key,
                outcome,
                native_request_id=native_id or "",
                detail=detail,
            )
        except ValueError:
            pass
    return item


def last_dispatched_at(target_key: str) -> float | None:
    if not store_exists():
        return None
    with closing(open_db()) as db:
        row = db.execute(
            "SELECT MAX(dispatched_at) FROM followups WHERE target_key=? AND status IN ('sent', 'uncertain')",
            (target_key,),
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None
