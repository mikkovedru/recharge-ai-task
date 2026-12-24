"""Canonical internal task and goal statuses and display-label conversion."""
from __future__ import annotations

from enum import Enum
import re


class TaskStatus(str, Enum):
    """Canonical internal representation for task and goal states."""

    ACTIVE = "active"
    RUNNING = "running"
    STOPPING = "stopping"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    WAITING_FOR_INPUT = "waiting_for_input"
    IDLE = "idle"
    SAVED = "saved"
    NOT_LOADED = "not_loaded"
    QUEUED = "queued"
    STARTING = "starting"
    NEEDS_ATTENTION = "needs_attention"
    PAUSED = "paused"
    STOPPED_BY_QUOTA = "stopped_by_quota"
    BUDGET_LIMITED = "budget_limited"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    NO_GOAL = "no_goal"
    ERROR = "error"
    DESKTOP_UNAVAILABLE = "desktop_unavailable"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"

    def __str__(self) -> str:
        return self.value


STATUS_LABELS: dict[TaskStatus, str] = {
    TaskStatus.ACTIVE: "Active",
    TaskStatus.RUNNING: "Running",
    TaskStatus.STOPPING: "Stopping",
    TaskStatus.WAITING_FOR_APPROVAL: "Waiting for approval",
    TaskStatus.WAITING_FOR_INPUT: "Waiting for input",
    TaskStatus.IDLE: "Idle",
    TaskStatus.SAVED: "Saved",
    TaskStatus.NOT_LOADED: "Not loaded",
    TaskStatus.QUEUED: "Queued",
    TaskStatus.STARTING: "Starting",
    TaskStatus.NEEDS_ATTENTION: "Needs attention",
    TaskStatus.PAUSED: "Paused",
    TaskStatus.STOPPED_BY_QUOTA: "Stopped by quota",
    TaskStatus.BUDGET_LIMITED: "Budget limited",
    TaskStatus.BLOCKED: "Blocked",
    TaskStatus.COMPLETED: "Complete",
    TaskStatus.CANCELLED: "Cancelled",
    TaskStatus.INTERRUPTED: "Interrupted",
    TaskStatus.NO_GOAL: "No goal",
    TaskStatus.ERROR: "Error",
    TaskStatus.DESKTOP_UNAVAILABLE: "Desktop unavailable",
    TaskStatus.UNAVAILABLE: "Unavailable",
    TaskStatus.UNKNOWN: "Unknown",
}

ACTIVE_TASK_STATUSES = frozenset({
    TaskStatus.ACTIVE,
    TaskStatus.RUNNING,
    TaskStatus.WAITING_FOR_APPROVAL,
    TaskStatus.WAITING_FOR_INPUT,
    TaskStatus.STOPPING,
})

GOAL_PROTECTED_STATUSES = frozenset({
    TaskStatus.BLOCKED,
    TaskStatus.BUDGET_LIMITED,
    TaskStatus.COMPLETED,
})

GOAL_STOPPED_STATUSES = frozenset({
    TaskStatus.PAUSED,
    TaskStatus.BLOCKED,
    TaskStatus.STOPPED_BY_QUOTA,
    TaskStatus.BUDGET_LIMITED,
})

_STATUS_ALIASES: dict[str, TaskStatus] = {
    "active": TaskStatus.ACTIVE,
    "running": TaskStatus.RUNNING,
    "turn_in_progress": TaskStatus.RUNNING,
    "cascade_run_status_running": TaskStatus.RUNNING,
    "stopping": TaskStatus.STOPPING,
    "cancelling": TaskStatus.STOPPING,
    "canceling": TaskStatus.STOPPING,
    "cascade_run_status_cancelling": TaskStatus.STOPPING,
    "cascade_run_status_canceling": TaskStatus.STOPPING,
    "waiting_for_approval": TaskStatus.WAITING_FOR_APPROVAL,
    "waiting_on_approval": TaskStatus.WAITING_FOR_APPROVAL,
    "approval_needed": TaskStatus.WAITING_FOR_APPROVAL,
    "waiting_for_input": TaskStatus.WAITING_FOR_INPUT,
    "waiting_on_user_input": TaskStatus.WAITING_FOR_INPUT,
    "reply_needed": TaskStatus.WAITING_FOR_INPUT,
    "idle": TaskStatus.IDLE,
    "no_active_turn": TaskStatus.IDLE,
    "cascade_run_status_idle": TaskStatus.IDLE,
    "saved": TaskStatus.SAVED,
    "saved_session": TaskStatus.SAVED,
    "not_loaded": TaskStatus.NOT_LOADED,
    "chat_not_loaded": TaskStatus.NOT_LOADED,
    "queued": TaskStatus.QUEUED,
    "starting": TaskStatus.STARTING,
    "needs_attention": TaskStatus.NEEDS_ATTENTION,
    "paused": TaskStatus.PAUSED,
    "stopped_by_quota": TaskStatus.STOPPED_BY_QUOTA,
    "usage_limited": TaskStatus.STOPPED_BY_QUOTA,
    "budget_limited": TaskStatus.BUDGET_LIMITED,
    "blocked": TaskStatus.BLOCKED,
    "complete": TaskStatus.COMPLETED,
    "completed": TaskStatus.COMPLETED,
    "cancelled": TaskStatus.CANCELLED,
    "canceled": TaskStatus.CANCELLED,
    "interrupted": TaskStatus.INTERRUPTED,
    "no_goal": TaskStatus.NO_GOAL,
    "error": TaskStatus.ERROR,
    "system_error": TaskStatus.ERROR,
    "turn_error": TaskStatus.ERROR,
    "desktop_unavailable": TaskStatus.DESKTOP_UNAVAILABLE,
    "unavailable": TaskStatus.UNAVAILABLE,
    "status_unavailable": TaskStatus.UNAVAILABLE,
    "unknown": TaskStatus.UNKNOWN,
}


def _normalize_key(raw: str) -> str:
    # Split camelCase boundaries so backend keys like usageLimited and
    # waitingOnUserInput normalize to the same form as snake_case labels.
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw.strip())
    return re.sub(r"[\s_-]+", "_", spaced.lower()).strip("_")


def parse_task_status(value: str | TaskStatus | None) -> TaskStatus:
    """Normalize a raw, display, or enum status value into a ``TaskStatus``."""
    if isinstance(value, TaskStatus):
        return value
    if not isinstance(value, str):
        return TaskStatus.UNAVAILABLE
    cleaned = value.strip()
    if not cleaned:
        return TaskStatus.UNAVAILABLE
    key = _normalize_key(cleaned)
    if not key:
        return TaskStatus.UNAVAILABLE
    return _STATUS_ALIASES.get(key, TaskStatus.UNKNOWN)


def parse_task_statuses(value: str | TaskStatus | None) -> tuple[TaskStatus, ...]:
    """Parse a single or ``' / '``-joined compound task status into ``TaskStatus`` values."""
    if isinstance(value, TaskStatus):
        return (value,)
    if not isinstance(value, str) or not value.strip():
        return (TaskStatus.UNAVAILABLE,)
    parts = [part.strip() for part in value.split(" / ") if part.strip()]
    if not parts:
        return (TaskStatus.UNAVAILABLE,)
    return tuple(parse_task_status(part) for part in parts)


def status_label(status: TaskStatus | str) -> str:
    """Return the user-facing display label for a status value."""
    if isinstance(status, TaskStatus):
        return STATUS_LABELS[status]
    if not isinstance(status, str):
        return STATUS_LABELS[TaskStatus.UNAVAILABLE]
    cleaned = status.strip()
    if not cleaned:
        return STATUS_LABELS[TaskStatus.UNAVAILABLE]
    if " / " in cleaned:
        return " / ".join(status_label(part) for part in cleaned.split(" / "))
    parsed = parse_task_status(cleaned)
    if parsed == TaskStatus.UNKNOWN:
        return STATUS_LABELS[TaskStatus.UNKNOWN] if _normalize_key(cleaned) == "unknown" else cleaned
    return STATUS_LABELS[parsed]
