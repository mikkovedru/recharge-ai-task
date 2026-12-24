"""Unified task scheduling and lifecycle model across recovery, follow-ups, and new chats."""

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
    "ScheduledTask",
    "TaskLifecycleState",
    "TaskOperationKind",
    "VALID_LIFECYCLE_TRANSITIONS",
    "collect_scheduled_tasks",
    "followup_status_to_lifecycle",
    "outcome_to_lifecycle_state",
    "queued_chat_phase_to_lifecycle",
    "validate_transition",
]
