"""Centralized per-stage timeout and exponential backoff policies."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math


def _validate_positive_finite(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a positive finite number")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0:
        raise ValueError(f"{label} must be a positive finite number")
    return numeric


@dataclass(frozen=True)
class TimeoutPolicy:
    """Per-stage timeout durations in seconds."""

    connection: float = 5.0
    initialization: float = 10.0
    admission: float = 15.0
    completion: float = 30.0
    verification: float = 10.0
    shutdown: float = 2.0

    def __post_init__(self) -> None:
        for field_name in (
            "connection",
            "initialization",
            "admission",
            "completion",
            "verification",
            "shutdown",
        ):
            numeric = _validate_positive_finite(getattr(self, field_name), f"Timeout '{field_name}'")
            object.__setattr__(self, field_name, numeric)

    def scaled(self, factor: float) -> TimeoutPolicy:
        """Return a new policy with every stage multiplied by ``factor``."""
        scale = _validate_positive_finite(factor, "Timeout scale factor")
        return TimeoutPolicy(
            connection=self.connection * scale,
            initialization=self.initialization * scale,
            admission=self.admission * scale,
            completion=self.completion * scale,
            verification=self.verification * scale,
            shutdown=self.shutdown * scale,
        )

    def with_overrides(self, **overrides: float) -> TimeoutPolicy:
        """Return a new policy with selected stage timeouts replaced."""
        return replace(self, **overrides)


@dataclass(frozen=True)
class BackoffPolicy:
    """Bounded exponential backoff policy with optional provider retry hints."""

    base_seconds: float = 5.0
    max_seconds: float = 300.0
    multiplier: float = 2.0

    def __post_init__(self) -> None:
        base = _validate_positive_finite(self.base_seconds, "Backoff 'base_seconds'")
        maximum = _validate_positive_finite(self.max_seconds, "Backoff 'max_seconds'")
        multiplier = _validate_positive_finite(self.multiplier, "Backoff 'multiplier'")
        if maximum < base:
            raise ValueError("Backoff 'max_seconds' must be greater than or equal to 'base_seconds'")
        if multiplier < 1.0:
            raise ValueError("Backoff 'multiplier' must be at least 1.0")
        object.__setattr__(self, "base_seconds", base)
        object.__setattr__(self, "max_seconds", maximum)
        object.__setattr__(self, "multiplier", multiplier)

    def delay_for(self, attempt: int, *, hint_seconds: float | None = None) -> float:
        """Compute bounded delay in seconds for a zero-based retry ``attempt``."""
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
            raise ValueError("Backoff attempt must be a non-negative integer")
        if (
            hint_seconds is not None
            and not isinstance(hint_seconds, bool)
            and isinstance(hint_seconds, (int, float))
        ):
            hint = float(hint_seconds)
            if math.isfinite(hint) and hint > 0:
                return min(self.max_seconds, hint)
        try:
            raw = self.base_seconds * (self.multiplier ** attempt)
        except OverflowError:
            return self.max_seconds
        return min(self.max_seconds, raw)


DEFAULT_TIMEOUTS = TimeoutPolicy()

CODEX_IPC_TIMEOUTS = TimeoutPolicy(
    connection=5.0,
    initialization=8.0,
    admission=10.0,
    completion=15.0,
    verification=10.0,
    shutdown=3.0,
)

HEADLESS_SESSION_TIMEOUTS = TimeoutPolicy(
    connection=3.0,
    initialization=10.0,
    admission=45.0,
    completion=300.0,
    verification=5.0,
    shutdown=3.0,
)

QUOTA_PROBE_TIMEOUTS = TimeoutPolicy(
    connection=5.0,
    initialization=15.0,
    admission=15.0,
    completion=15.0,
    verification=5.0,
    shutdown=1.0,
)

DEFAULT_BACKOFF = BackoffPolicy()
