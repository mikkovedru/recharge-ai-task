"""Canonical delivery outcome values and per-action outcome records."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class DeliveryOutcome(str, Enum):
    """Canonical result classification for a delivery attempt or single action."""

    ACCEPTED = "accepted"
    ALREADY_SATISFIED = "already_satisfied"
    TEMPORARILY_WITHHELD = "temporarily_withheld"
    PERMANENTLY_REJECTED = "permanently_rejected"
    UNCERTAIN = "uncertain"
    CANCELLED = "cancelled"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class ActionOutcome:
    """Outcome recorded for an individual action such as 'goal' or 'prompt'."""

    action: str
    outcome: DeliveryOutcome
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, DeliveryOutcome):
            object.__setattr__(self, "outcome", DeliveryOutcome(self.outcome))


_OUTCOME_FLAGS: dict[DeliveryOutcome, dict[str, bool]] = {
    DeliveryOutcome.ACCEPTED: {
        "success": True,
        "retryable": True,
        "skipped": False,
        "uncertain": False,
    },
    DeliveryOutcome.ALREADY_SATISFIED: {
        "success": True,
        "retryable": True,
        "skipped": True,
        "uncertain": False,
    },
    DeliveryOutcome.TEMPORARILY_WITHHELD: {
        "success": False,
        "retryable": True,
        "skipped": False,
        "uncertain": False,
    },
    DeliveryOutcome.PERMANENTLY_REJECTED: {
        "success": False,
        "retryable": False,
        "skipped": False,
        "uncertain": False,
    },
    DeliveryOutcome.UNCERTAIN: {
        "success": False,
        "retryable": False,
        "skipped": False,
        "uncertain": True,
    },
    DeliveryOutcome.CANCELLED: {
        "success": False,
        "retryable": True,
        "skipped": False,
        "uncertain": False,
    },
}

FINAL_DELIVERY_OUTCOMES = frozenset({
    DeliveryOutcome.ACCEPTED,
    DeliveryOutcome.ALREADY_SATISFIED,
    DeliveryOutcome.PERMANENTLY_REJECTED,
    DeliveryOutcome.UNCERTAIN,
})

RETRYABLE_DELIVERY_OUTCOMES = frozenset({
    DeliveryOutcome.TEMPORARILY_WITHHELD,
    DeliveryOutcome.CANCELLED,
})


def derive_delivery_outcome(
    *,
    success: bool,
    retryable: bool,
    skipped: bool,
    uncertain: bool,
    cancelled: bool = False,
    terminal_state: str = "",
) -> DeliveryOutcome:
    """Map legacy delivery booleans to a single canonical ``DeliveryOutcome``."""
    del terminal_state  # Reserved for explicit terminal-state mapping if needed.
    if cancelled:
        return DeliveryOutcome.CANCELLED
    if uncertain:
        return DeliveryOutcome.UNCERTAIN
    if skipped:
        return DeliveryOutcome.ALREADY_SATISFIED
    if success:
        return DeliveryOutcome.ACCEPTED
    if retryable:
        return DeliveryOutcome.TEMPORARILY_WITHHELD
    return DeliveryOutcome.PERMANENTLY_REJECTED


def outcome_to_flags(outcome: DeliveryOutcome) -> dict[str, bool]:
    """Return consistent legacy boolean flags for a ``DeliveryOutcome``."""
    return dict(_OUTCOME_FLAGS[DeliveryOutcome(outcome)])
