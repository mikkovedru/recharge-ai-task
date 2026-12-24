"""Unified task scheduling and lifecycle model across recovery, follow-ups, and new chats."""

from .concurrency import (
    ConcurrencyPolicy,
    DELIVERY_CHANNELS,
    DeliveryCoordinator,
    delivery_channel_for,
    session_key_for,
)
from .execution_gate import (
    BlockReason,
    ExecutionContext,
    GateDecision,
    evaluate_execution_gate,
)
from .lifecycle import (
    ScheduledTask,
    TaskLifecycleState,
    TaskOperationKind,
    VALID_LIFECYCLE_TRANSITIONS,
    collect_scheduled_tasks,
    followup_status_to_lifecycle,
    outcome_to_lifecycle_state,
    queued_chat_phase_to_lifecycle,
    validate_transition,
)

__all__ = [
    "BlockReason",
    "ConcurrencyPolicy",
    "DELIVERY_CHANNELS",
    "DeliveryCoordinator",
    "ExecutionContext",
    "GateDecision",
    "ScheduledTask",
    "TaskLifecycleState",
    "TaskOperationKind",
    "VALID_LIFECYCLE_TRANSITIONS",
    "collect_scheduled_tasks",
    "delivery_channel_for",
    "evaluate_execution_gate",
    "followup_status_to_lifecycle",
    "outcome_to_lifecycle_state",
    "queued_chat_phase_to_lifecycle",
    "session_key_for",
    "validate_transition",
]
