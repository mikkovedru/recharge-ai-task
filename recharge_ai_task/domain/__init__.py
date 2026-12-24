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
from .models import (
    RecoveryPolicy,
    SessionIdentity,
    SessionSnapshot,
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
from .timeouts import (
    BackoffPolicy,
    CODEX_IPC_TIMEOUTS,
    DEFAULT_BACKOFF,
    DEFAULT_TIMEOUTS,
    HEADLESS_SESSION_TIMEOUTS,
    QUOTA_PROBE_TIMEOUTS,
    TimeoutPolicy,
)

__all__ = [
    "ACTIVE_TASK_STATUSES",
    "ActionOutcome",
    "BackoffPolicy",
    "CODEX_IPC_TIMEOUTS",
    "DEFAULT_BACKOFF",
    "DEFAULT_TIMEOUTS",
    "DefinitiveRejection",
    "DeliveryOutcome",
    "DeliveryUncertain",
    "FINAL_DELIVERY_OUTCOMES",
    "GOAL_PROTECTED_STATUSES",
    "GOAL_STOPPED_STATUSES",
    "HEADLESS_SESSION_TIMEOUTS",
    "ProfileMismatch",
    "ProviderUnavailable",
    "QUOTA_PROBE_TIMEOUTS",
    "RETRYABLE_DELIVERY_OUTCOMES",
    "RechargeError",
    "RecoveryPolicy",
    "STATUS_LABELS",
    "SessionBusy",
    "SessionIdentity",
    "SessionSnapshot",
    "TaskStatus",
    "TimeoutPolicy",
    "UnsupportedCapability",
    "classify_execution_error",
    "derive_delivery_outcome",
    "outcome_to_flags",
    "parse_task_status",
    "parse_task_statuses",
    "status_label",
]
