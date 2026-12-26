"""Common task lifecycle model uniting recovery, follow-ups, and queued new chats."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
import time
from types import MappingProxyType
from typing import TYPE_CHECKING

from ..config import AppConfig
from ..domain.outcomes import DeliveryOutcome

if TYPE_CHECKING:
    from ..storage.retry_records import RetryRecord
    from ..targets import Target


class TaskOperationKind(str, Enum):
    """Canonical operation performed by a scheduled Recharge task."""

    SEND_MESSAGE = "send_message"
    RESUME_GOAL = "resume_goal"
    CREATE_CHAT = "create_chat"
    PUSH_NATIVE_QUEUE = "push_native_queue"
    QUOTA_PING = "quota_ping"

    def __str__(self) -> str:
        return self.value


class TaskLifecycleState(str, Enum):
    """Explicit lifecycle states shared across recovery, follow-up, and new-chat tasks."""

    QUEUED = "queued"
    WAITING_FOR_CONDITIONS = "waiting_for_conditions"
    READY = "ready"
    CLAIMED = "claimed"
    DISPATCHED = "dispatched"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"

    def __str__(self) -> str:
        return self.value


VALID_LIFECYCLE_TRANSITIONS: Mapping[TaskLifecycleState, frozenset[TaskLifecycleState]] = MappingProxyType({
    TaskLifecycleState.QUEUED: frozenset({
        TaskLifecycleState.WAITING_FOR_CONDITIONS,
        TaskLifecycleState.READY,
        TaskLifecycleState.CLAIMED,
        TaskLifecycleState.REJECTED,
    }),
    TaskLifecycleState.WAITING_FOR_CONDITIONS: frozenset({
        TaskLifecycleState.READY,
        TaskLifecycleState.QUEUED,
        TaskLifecycleState.REJECTED,
    }),
    TaskLifecycleState.READY: frozenset({
        TaskLifecycleState.CLAIMED,
        TaskLifecycleState.WAITING_FOR_CONDITIONS,
        TaskLifecycleState.REJECTED,
    }),
    TaskLifecycleState.CLAIMED: frozenset({
        TaskLifecycleState.DISPATCHED,
        TaskLifecycleState.WAITING_FOR_CONDITIONS,
        TaskLifecycleState.REJECTED,
        TaskLifecycleState.UNCERTAIN,
    }),
    TaskLifecycleState.DISPATCHED: frozenset({
        TaskLifecycleState.ACCEPTED,
        TaskLifecycleState.REJECTED,
        TaskLifecycleState.UNCERTAIN,
        TaskLifecycleState.WAITING_FOR_CONDITIONS,
    }),
    TaskLifecycleState.ACCEPTED: frozenset(),
    TaskLifecycleState.REJECTED: frozenset({TaskLifecycleState.QUEUED}),
    # Uncertain operations must never auto-transition without explicit resolution.
    TaskLifecycleState.UNCERTAIN: frozenset(),
})


def validate_transition(
    current: TaskLifecycleState | str,
    nxt: TaskLifecycleState | str,
) -> TaskLifecycleState:
    """Validate and return ``nxt`` if ``current -> nxt`` is a legal lifecycle transition."""
    cur_state = current if isinstance(current, TaskLifecycleState) else TaskLifecycleState(current)
    next_state = nxt if isinstance(nxt, TaskLifecycleState) else TaskLifecycleState(nxt)
    if next_state not in VALID_LIFECYCLE_TRANSITIONS[cur_state]:
        raise ValueError(f"Illegal task lifecycle transition: {cur_state.value} -> {next_state.value}")
    return next_state


def outcome_to_lifecycle_state(outcome: DeliveryOutcome | str) -> TaskLifecycleState:
    """Map a canonical :class:`DeliveryOutcome` to its resulting :class:`TaskLifecycleState`."""
    value = outcome if isinstance(outcome, DeliveryOutcome) else DeliveryOutcome(outcome)
    if value in (DeliveryOutcome.ACCEPTED, DeliveryOutcome.ALREADY_SATISFIED):
        return TaskLifecycleState.ACCEPTED
    if value is DeliveryOutcome.PERMANENTLY_REJECTED:
        return TaskLifecycleState.REJECTED
    if value is DeliveryOutcome.UNCERTAIN:
        return TaskLifecycleState.UNCERTAIN
    return TaskLifecycleState.WAITING_FOR_CONDITIONS


_FOLLOWUP_STATUS_MAP: Mapping[str, TaskLifecycleState] = MappingProxyType({
    "queued": TaskLifecycleState.QUEUED,
    "dispatching": TaskLifecycleState.CLAIMED,
    "native_queued": TaskLifecycleState.DISPATCHED,
    "sent": TaskLifecycleState.ACCEPTED,
    "failed": TaskLifecycleState.REJECTED,
    "uncertain": TaskLifecycleState.UNCERTAIN,
})

_QUEUED_CHAT_PHASE_MAP: Mapping[str, TaskLifecycleState] = MappingProxyType({
    "queued": TaskLifecycleState.QUEUED,
    "creating": TaskLifecycleState.CLAIMED,
    "created": TaskLifecycleState.WAITING_FOR_CONDITIONS,
    "started": TaskLifecycleState.ACCEPTED,
    "launched": TaskLifecycleState.DISPATCHED,
    "uncertain": TaskLifecycleState.UNCERTAIN,
})


def followup_status_to_lifecycle(status: str) -> TaskLifecycleState:
    """Translate a persisted follow-up queue status into a :class:`TaskLifecycleState`."""
    key = str(status or "").strip().lower()
    if key not in _FOLLOWUP_STATUS_MAP:
        raise ValueError(f"Unknown follow-up status: {status!r}")
    return _FOLLOWUP_STATUS_MAP[key]


def queued_chat_phase_to_lifecycle(phase: str) -> TaskLifecycleState:
    """Translate a persisted queued new-chat phase into a :class:`TaskLifecycleState`."""
    key = str(phase or "").strip().lower()
    if key not in _QUEUED_CHAT_PHASE_MAP:
        raise ValueError(f"Unknown queued chat phase: {phase!r}")
    return _QUEUED_CHAT_PHASE_MAP[key]


@dataclass(frozen=True)
class ScheduledTask:
    """Unified read-only projection of an active recovery, follow-up, or new-chat task."""

    task_id: str
    operation: TaskOperationKind
    state: TaskLifecycleState
    provider: str
    profile: str
    session_key: str
    title: str
    scheduled_at: float | None = None
    conditions: tuple[str, ...] = ()
    source: str = ""
    idempotency_key: str = ""
    detail: str = ""
    timing_kind: str = "scheduled"
    depends_on: tuple[str, ...] = ()
    queue_after: str = ""


def _resolve_new_chat_task(
    target: Target,
    snap: dict | None,
    *,
    grace_seconds: int,
    reset_at: float | None,
    now_ts: float,
) -> ScheduledTask:
    phase = (snap or {}).get("phase") or "queued"
    state = queued_chat_phase_to_lifecycle(phase)
    scheduled_at: float | None = None
    conditions: tuple[str, ...]

    if phase == "uncertain":
        conditions = ("Needs inspection before retry",)
    elif phase == "creating":
        conditions = ("Chat creation in progress",)
    elif phase == "created":
        conditions = ("Waiting for initial delivery",)
    elif phase == "launched":
        conditions = ("Waiting for terminal prompt confirmation",)
    else:
        queued_at = (snap or {}).get("queued_at")
        if reset_at is not None and reset_at > now_ts:
            state = TaskLifecycleState.WAITING_FOR_CONDITIONS
            scheduled_at = float(reset_at) + grace_seconds
            conditions = ("Waiting for quota reset",)
        elif isinstance(queued_at, (int, float)) and now_ts < float(queued_at) + grace_seconds:
            state = TaskLifecycleState.WAITING_FOR_CONDITIONS
            scheduled_at = float(queued_at) + grace_seconds
            conditions = ("Waiting for grace period",)
        else:
            state = TaskLifecycleState.READY
            scheduled_at = now_ts
            conditions = ("Ready",)

    return ScheduledTask(
        task_id=f"new_chat:{target.key}",
        operation=TaskOperationKind.CREATE_CHAT,
        state=state,
        provider=target.provider,
        profile=target.instance or "",
        session_key=target.key,
        title=target.title,
        scheduled_at=scheduled_at,
        conditions=conditions,
        source="new_chat",
        idempotency_key=str((snap or {}).get("idempotency_key") or ""),
        detail=str((snap or {}).get("detail") or ""),
    )


def _resolve_recovery_state(
    retry: RetryRecord | None,
    *,
    reset_at: float | None,
    grace_seconds: int,
    now_ts: float,
) -> tuple[TaskLifecycleState, float | None, tuple[str, ...]]:
    from ..storage.retry_records import FailureCategory

    if retry is not None and not retry.eligible:
        if retry.last_outcome == DeliveryOutcome.UNCERTAIN.value:
            return TaskLifecycleState.UNCERTAIN, None, ("Unresolved uncertain delivery",)
        if retry.failure_category is FailureCategory.AUTH:
            return TaskLifecycleState.WAITING_FOR_CONDITIONS, None, ("Waiting for authentication",)
        if retry.last_outcome == DeliveryOutcome.PERMANENTLY_REJECTED.value:
            return TaskLifecycleState.REJECTED, None, ("Rejected — requires review",)
        if retry.last_outcome in (DeliveryOutcome.ACCEPTED.value, DeliveryOutcome.ALREADY_SATISFIED.value):
            return TaskLifecycleState.ACCEPTED, None, ("Completed for current incident",)
    if retry is not None and retry.eligible and now_ts < retry.next_attempt_at:
        return TaskLifecycleState.WAITING_FOR_CONDITIONS, retry.next_attempt_at, ("Waiting for backoff",)
    if reset_at is not None and reset_at > now_ts:
        return TaskLifecycleState.WAITING_FOR_CONDITIONS, float(reset_at) + grace_seconds, ("Waiting for quota reset",)
    return TaskLifecycleState.READY, now_ts, ("Ready",)


def collect_scheduled_tasks(
    config: AppConfig | None = None,
    *,
    quota_resets: Mapping[str, float] | None = None,
    now: float | None = None,
) -> list[ScheduledTask]:
    """Collect active recovery, follow-up, and queued new-chat tasks in deterministic order."""
    from .. import followup_queue, queued_chats
    from ..storage.retry_records import RetryStore

    cfg = config if config is not None else AppConfig.load()
    now_ts = float(time.time() if now is None else now)
    resets = quota_resets or {}

    chosen = cfg.chosen_targets()
    target_map = {target.key: target for target in chosen}
    monitored = cfg.monitored_targets()
    new_chat_keys = [t.key for t in monitored if t.new_chat is not None]
    task_snaps = queued_chats.snapshots(new_chat_keys) if new_chat_keys else {}
    retry_by_key = {rec.target_key: rec for rec in RetryStore().list_records()}

    tasks: list[ScheduledTask] = []
    paused_set = frozenset(cfg.paused_providers)

    def _pause_note(provider: str) -> str | None:
        if cfg.global_paused:
            return "Paused globally"
        if provider in paused_set:
            return "Provider paused"
        return None

    for target in monitored:
        reset_at = resets.get(target.provider)
        pause_note = _pause_note(target.provider)
        if target.new_chat is not None:
            snap = task_snaps.get(target.key)
            phase = (snap or {}).get("phase") or "queued"
            if phase != "started":
                task = _resolve_new_chat_task(
                    target,
                    snap,
                    grace_seconds=cfg.grace_seconds,
                    reset_at=reset_at,
                    now_ts=now_ts,
                )
                if pause_note and task.state not in {
                    TaskLifecycleState.CLAIMED,
                    TaskLifecycleState.DISPATCHED,
                    TaskLifecycleState.ACCEPTED,
                    TaskLifecycleState.REJECTED,
                    TaskLifecycleState.UNCERTAIN,
                }:
                    new_conds = (pause_note, *(c for c in task.conditions if c != pause_note and c != "Ready"))
                    task = replace(task, state=TaskLifecycleState.WAITING_FOR_CONDITIONS, conditions=new_conds)
                tasks.append(task)
                continue

        prompt, goal = target.signal_actions(cfg.goal_mode)
        retry = retry_by_key.get(target.key)
        state, scheduled_at, conditions = _resolve_recovery_state(
            retry,
            reset_at=reset_at,
            grace_seconds=cfg.grace_seconds,
            now_ts=now_ts,
        )
        if pause_note and state not in {
            TaskLifecycleState.CLAIMED,
            TaskLifecycleState.DISPATCHED,
            TaskLifecycleState.ACCEPTED,
            TaskLifecycleState.REJECTED,
            TaskLifecycleState.UNCERTAIN,
        }:
            state = TaskLifecycleState.WAITING_FOR_CONDITIONS
            conditions = (pause_note, *(c for c in conditions if c != pause_note and c != "Ready"))
        detail = retry.detail if retry is not None else ""
        if prompt:
            tasks.append(
                ScheduledTask(
                    task_id=f"recovery:{target.key}:prompt",
                    operation=TaskOperationKind.SEND_MESSAGE,
                    state=state,
                    provider=target.provider,
                    profile=target.instance or "",
                    session_key=target.key,
                    title=target.title,
                    scheduled_at=scheduled_at,
                    conditions=conditions,
                    source="recovery",
                    detail=detail,
                )
            )
        if goal:
            tasks.append(
                ScheduledTask(
                    task_id=f"recovery:{target.key}:goal",
                    operation=TaskOperationKind.RESUME_GOAL,
                    state=state,
                    provider=target.provider,
                    profile=target.instance or "",
                    session_key=target.key,
                    title=target.title,
                    scheduled_at=scheduled_at,
                    conditions=conditions,
                    source="recovery",
                    detail=detail,
                )
            )

    all_followups = followup_queue.list_followups()
    pending_followups = [item for item in all_followups if item.status != "sent"]
    dep_lookup = {entry.id: entry for entry in all_followups}
    queue_heads: dict[str, str] = {}

    for item in pending_followups:
        from .dependencies import DependencyKind
        dependencies = tuple(
            f"followup:{cond.depends_on_id}" for cond in item.conditions
            if cond.kind is DependencyKind.FOLLOWUP_COMPLETED
            and getattr(dep_lookup.get(str(cond.depends_on_id)), "status", "") != "sent"
        )
        # Submission order is separate from an explicit completion prerequisite.
        # Provider-held entries do not prevent subsequent native queue pushes.
        queue_after = queue_heads.get(item.target_key, "") if item.status == "queued" else ""
        if item.status != "native_queued":
            queue_heads[item.target_key] = f"followup:{item.id}"
        target = target_map.get(item.target_key)
        if item.kind == "goal":
            operation = TaskOperationKind.RESUME_GOAL
        elif item.delivery_mode == "native":
            operation = TaskOperationKind.PUSH_NATIVE_QUEUE
        else:
            operation = TaskOperationKind.SEND_MESSAGE
        state = followup_status_to_lifecycle(item.status)
        reset_at = resets.get(item.provider)
        scheduled_at = None
        if state is TaskLifecycleState.QUEUED:
            dep_notes: list[str] = []
            if item.conditions:
                from .dependencies import DependencyKind, condition_label
                for cond in item.conditions:
                    if cond.kind is DependencyKind.FOLLOWUP_COMPLETED:
                        dep = dep_lookup.get(str(cond.depends_on_id))
                        if dep is not None and getattr(dep, "status", "") == "sent":
                            continue
                    dep_notes.append(condition_label(cond))
            if dep_notes:
                state = TaskLifecycleState.WAITING_FOR_CONDITIONS
                base_conditions: list[str] = []
                if reset_at is not None and reset_at > now_ts:
                    base_conditions.append("Waiting for quota reset")
                    scheduled_at = float(reset_at) + cfg.grace_seconds
                base_conditions.extend(dep_notes)
                conditions = tuple(base_conditions)
            elif reset_at is not None and reset_at > now_ts:
                conditions = ("Waiting for quota reset", "Waiting for idle session")
                scheduled_at = float(reset_at) + cfg.grace_seconds
            else:
                conditions = ("Waiting for idle session",)
        elif state is TaskLifecycleState.CLAIMED:
            conditions = ("Dispatch in progress",)
        elif state is TaskLifecycleState.DISPATCHED:
            conditions = ("Queued natively; awaiting completion",)
        else:
            conditions = ()
        pause_note = _pause_note(item.provider)
        if pause_note and state in {TaskLifecycleState.QUEUED, TaskLifecycleState.WAITING_FOR_CONDITIONS}:
            state = TaskLifecycleState.WAITING_FOR_CONDITIONS
            conditions = (pause_note, *(c for c in conditions if c != pause_note))
        tasks.append(
            ScheduledTask(
                task_id=f"followup:{item.id}",
                operation=operation,
                state=state,
                provider=item.provider,
                profile=target.instance if target is not None else "",
                session_key=item.target_key,
                title=target.title if target is not None else item.target_key,
                scheduled_at=scheduled_at,
                conditions=conditions,
                source="followup",
                idempotency_key=item.idempotency_key,
                detail=item.detail,
                depends_on=dependencies,
                queue_after=queue_after,
            )
        )

    tasks.extend(_collect_ping_tasks(now_ts))
    tasks.sort(
        key=lambda t: (t.scheduled_at is None, t.scheduled_at or 0.0, t.provider, t.title, t.task_id)
    )
    return tasks


def _collect_ping_tasks(now_ts: float) -> list[ScheduledTask]:
    """Project saved ping schedules without quota probes or provider execution."""
    from ..pings import PingStore, QUOTA_TRACKED_PROVIDERS, evaluate_ping

    tasks = []
    for ping in PingStore().list_pings(enabled_only=True):
        running = ping.last_status == "running"
        automatic = ping.mode in ("auto_5h", "auto_weekly") and ping.provider in QUOTA_TRACKED_PROVIDERS
        conditions = []
        scheduled_at = None
        if running:
            state = TaskLifecycleState.CLAIMED
            conditions.append("Ping in progress")
        elif automatic and ping.next_run_at is None:
            state = TaskLifecycleState.WAITING_FOR_CONDITIONS
            conditions.append("Waiting for a matching quota observation from the ping scheduler")
        else:
            decision = None if automatic else evaluate_ping(ping, now_ts)
            if decision is not None and decision.window_state == "completed":
                continue
            scheduled_at = ping.next_run_at if automatic else decision.next_run_at
            due = scheduled_at is not None and scheduled_at <= now_ts
            state = TaskLifecycleState.READY if due else TaskLifecycleState.QUEUED
            if automatic:
                conditions.append("Quota-dependent schedule; actual execution time is not confirmed")
            elif decision is not None:
                conditions.append(decision.reason)
        if ping.quota_group:
            conditions.append(f"Quota pool: {ping.quota_group}")
        if ping.active_hours_enabled and ping.mode == "auto_5h":
            conditions.append(f"Active hours: {ping.active_start}–{ping.active_end}")
        tasks.append(ScheduledTask(
            task_id=f"ping:{ping.id}", operation=TaskOperationKind.QUOTA_PING, state=state,
            provider=ping.provider, profile=ping.profile or "", session_key=f"ping:{ping.id}",
            title=ping.display_name(), scheduled_at=scheduled_at, conditions=tuple(conditions),
            source="ping", detail=ping.last_detail,
            timing_kind="forecast" if automatic else "scheduled",
        ))
    return tasks
