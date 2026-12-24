"""Durable per-chat follow-up messages and goals with hybrid native/watched dispatch."""
from __future__ import annotations

import logging
from pathlib import Path
import sqlite3
import time

from .activity import record as record_activity
from .delivery_status import append_status
from .domain.errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    RechargeError,
    UnsupportedCapability,
)
from .domain.outcomes import DeliveryOutcome
from .domain.statuses import GOAL_STOPPED_STATUSES, TaskStatus, parse_task_status
from .followup_store import (
    ACTIVE_STATUSES,
    DispatchOutcome,
    FollowUpItem,
    QueueCapability,
    STOP_TRACKING_STATUSES,
    VALID_DELIVERY_MODES,
    VALID_KINDS,
    VALID_STATUSES,
    VALID_TRIGGERS,
    _FOLLOWUPS_STORE_TAG,
    _SCHEMA_VERSION,
    add_followup,
    check_item_conditions as _check_item_conditions,
    claim_item as _claim_item,
    clear_finished,
    db_path as _db_path,
    delete_followup,
    finish_item as _finish_item,
    get_followup,
    has_pending_followups,
    item_lifecycle_state as _item_lifecycle_state,
    last_dispatched_at as _last_dispatched_at,
    list_followups,
    move_followup,
    normalize_conditions as _normalize_conditions,
    normalize_fields as _normalize_fields,
    open_db as _db,
    pending_counts,
    pending_target_keys,
    provider_queue_capability,
    recover_dead_claims as _recover_dead_claims,
    remove_followup as _remove_followup,
    requeue_followup,
    row_to_item as _row_to_item,
    stop_tracking_followup,
    store_exists as _store_exists,
    update_followup,
    validate_followup_transition as _validate_followup_transition,
    validate_no_cycles as _validate_no_cycles,
)

_NATIVE_QUEUE_BLOCKED_GOAL_STATUSES = GOAL_STOPPED_STATUSES | frozenset({TaskStatus.ERROR})

_log = logging.getLogger("recharge-ai-task.followup")

DEFAULT_COOLDOWN_SECONDS = 15.0
DEFAULT_TRANSCRIPT_SETTLE_SECONDS = 5.0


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


def _effective_pause_state(
    *,
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
) -> tuple[bool, frozenset[str]]:
    if global_paused is not None and paused_providers is not None:
        return bool(global_paused), frozenset(paused_providers)
    from .config import AppConfig

    cfg = AppConfig.load()
    return (
        bool(cfg.global_paused) if global_paused is None else bool(global_paused),
        frozenset(cfg.paused_providers) if paused_providers is None else frozenset(paused_providers),
    )


def push_codex_native_queue(
    target,
    item: FollowUpItem,
    *,
    source: str = "automatic",
    require_active: bool = True,
    fallback_on_unsupported: bool = True,
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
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
    g_paused, p_paused = _effective_pause_state(
        global_paused=global_paused, paused_providers=paused_providers
    )
    gate = evaluate_execution_gate(
        ExecutionContext(
            target=live,
            action="followup",
            manual=(source == "manual"),
            global_paused=g_paused,
            paused_providers=p_paused,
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


def push_ready_native_followups(
    target,
    *,
    source: str = "automatic",
    require_active: bool = False,
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
) -> list[DispatchOutcome]:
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
        outcome = push_codex_native_queue(
            live,
            item,
            source=source,
            require_active=require_active,
            global_paused=global_paused,
            paused_providers=paused_providers,
        )
        outcomes.append(outcome)
        if outcome.status != "native_queued":
            break
    return outcomes


def _dispatch_codex_watched(
    live,
    item: FollowUpItem,
    *,
    source: str = "automatic",
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
) -> DispatchOutcome:
    from .goal_control import NativeGoals
    from .scheduler.execution_gate import ExecutionContext, evaluate_execution_gate
    from .target_delivery import _send_thread, recover_target

    g_paused, p_paused = _effective_pause_state(
        global_paused=global_paused, paused_providers=paused_providers
    )
    gate = evaluate_execution_gate(
        ExecutionContext(
            target=live,
            action="followup",
            manual=(source == "manual"),
            global_paused=g_paused,
            paused_providers=p_paused,
        )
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
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
) -> DispatchOutcome:
    from .scheduler.execution_gate import ExecutionContext, evaluate_execution_gate
    from .session_delivery import continue_session

    g_paused, p_paused = _effective_pause_state(
        global_paused=global_paused, paused_providers=paused_providers
    )
    gate = evaluate_execution_gate(
        ExecutionContext(
            target=live,
            action="followup",
            manual=(source == "manual"),
            global_paused=g_paused,
            paused_providers=p_paused,
        )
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


def _process_codex_target(
    target,
    live,
    head: FollowUpItem,
    *,
    cooldown_seconds: float,
    now: float,
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
) -> list[DispatchOutcome]:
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
                return push_ready_native_followups(
                    live, source="automatic", require_active=False,
                    global_paused=global_paused, paused_providers=paused_providers,
                )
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

    return [_dispatch_codex_watched(
        live, head, source="automatic", global_paused=global_paused, paused_providers=paused_providers
    )]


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
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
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
        global_paused=global_paused, paused_providers=paused_providers,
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
    global_paused: bool | None = None,
    paused_providers: frozenset[str] | None = None,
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
            res = _process_codex_target(
                target, live, head, cooldown_seconds=cooldown_seconds, now=now,
                global_paused=global_paused, paused_providers=paused_providers,
            )
            outcomes.extend(res)
            if res and res[-1].status == "sent" and res[-1].item.kind == "message":
                outcomes.extend(push_ready_native_followups(
                    live, source="automatic", require_active=False,
                    global_paused=global_paused, paused_providers=paused_providers,
                ))
        elif live.kind == "session" and live.provider in ("antigravity", "claude", "muse", "opencode", "gemini"):
            outcomes.extend(_process_session_target(
                target, live, head,
                cooldown_seconds=cooldown_seconds,
                settle_seconds=settle_seconds,
                now=now,
                enter_presses=enter_presses,
                key_delay=key_delay,
                global_paused=global_paused,
                paused_providers=paused_providers,
            ))
    return outcomes
