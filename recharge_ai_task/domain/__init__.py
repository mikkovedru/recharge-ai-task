"""Shared domain types and normalization helpers."""

from .statuses import (
    ACTIVE_TASK_STATUSES,
    GOAL_PROTECTED_STATUSES,
    GOAL_STOPPED_STATUSES,
    STATUS_LABELS,
    TaskStatus,
    parse_task_status,
    parse_task_statuses,
    status_label,
)

__all__ = [
    "ACTIVE_TASK_STATUSES",
    "GOAL_PROTECTED_STATUSES",
    "GOAL_STOPPED_STATUSES",
    "STATUS_LABELS",
    "TaskStatus",
    "parse_task_status",
    "parse_task_statuses",
    "status_label",
]
