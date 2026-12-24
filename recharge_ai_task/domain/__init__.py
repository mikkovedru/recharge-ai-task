"""Shared domain types and normalization helpers."""

from .outcomes import (
    ActionOutcome,
    DeliveryOutcome,
    FINAL_DELIVERY_OUTCOMES,
    RETRYABLE_DELIVERY_OUTCOMES,
    derive_delivery_outcome,
    outcome_to_flags,
)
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
    "ActionOutcome",
    "DeliveryOutcome",
    "FINAL_DELIVERY_OUTCOMES",
    "GOAL_PROTECTED_STATUSES",
    "GOAL_STOPPED_STATUSES",
    "RETRYABLE_DELIVERY_OUTCOMES",
    "STATUS_LABELS",
    "TaskStatus",
    "derive_delivery_outcome",
    "outcome_to_flags",
    "parse_task_status",
    "parse_task_statuses",
    "status_label",
]
