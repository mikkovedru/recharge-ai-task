"""Unified task scheduling and lifecycle model across recovery, follow-ups, and new chats."""

from .budgets import (
    BudgetDecision,
    BudgetPolicy,
    QuietHoursWindow,
    count_delivered_messages,
    evaluate_budget,
    quota_remaining_percent,
    record_budget_event,
    sort_targets_by_priority,
)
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
    "BudgetDecision",
    "BudgetPolicy",
    "ConcurrencyPolicy",
    "DELIVERY_CHANNELS",
    "DeliveryCoordinator",
    "ExecutionContext",
    "GateDecision",
    "QuietHoursWindow",
    "ScheduledTask",
    "TaskLifecycleState",
    "TaskOperationKind",
    "VALID_LIFECYCLE_TRANSITIONS",
    "collect_scheduled_tasks",
    "count_delivered_messages",
    "delivery_channel_for",
    "evaluate_budget",
    "evaluate_execution_gate",
    "followup_status_to_lifecycle",
    "outcome_to_lifecycle_state",
    "queued_chat_phase_to_lifecycle",
    "quota_remaining_percent",
    "record_budget_event",
    "session_key_for",
    "sort_targets_by_priority",
    "validate_transition",
]
