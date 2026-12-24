"""Shared domain types and normalization helpers."""

from .errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    ProfileMismatch,
    ProviderUnavailable,
    RechargeError,
    SessionBusy,
    UnsupportedCapability,
    classify_execution_error,
)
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
    "DefinitiveRejection",
    "DeliveryOutcome",
    "DeliveryUncertain",
    "FINAL_DELIVERY_OUTCOMES",
    "GOAL_PROTECTED_STATUSES",
    "GOAL_STOPPED_STATUSES",
    "ProfileMismatch",
    "ProviderUnavailable",
    "RETRYABLE_DELIVERY_OUTCOMES",
    "RechargeError",
    "STATUS_LABELS",
    "SessionBusy",
    "TaskStatus",
    "UnsupportedCapability",
    "classify_execution_error",
    "derive_delivery_outcome",
    "outcome_to_flags",
    "parse_task_status",
    "parse_task_statuses",
    "status_label",
]
