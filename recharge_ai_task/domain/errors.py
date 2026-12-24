"""Typed execution errors mapped to canonical DeliveryOutcome values."""
from __future__ import annotations

from .outcomes import DeliveryOutcome


class RechargeError(RuntimeError):
    """Base class for typed execution failures across providers."""

    default_outcome: DeliveryOutcome = DeliveryOutcome.PERMANENTLY_REJECTED

    def __init__(self, message: str = "", *, retryable: bool | None = None) -> None:
        super().__init__(message)
        self.retryable: bool | None = retryable


class ProviderUnavailable(RechargeError):
    """Provider binary, daemon, socket, or desktop app is unavailable before dispatch."""

    default_outcome = DeliveryOutcome.TEMPORARILY_WITHHELD

    def __init__(self, message: str = "", *, retryable: bool = True) -> None:
        super().__init__(message, retryable=retryable)


class ProfileMismatch(RechargeError):
    """Target belongs to a different provider profile than the active/monitored one."""

    default_outcome = DeliveryOutcome.PERMANENTLY_REJECTED

    def __init__(self, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


class SessionBusy(RechargeError):
    """Target session is active, waiting for input/approval, or claimed by another worker."""

    default_outcome = DeliveryOutcome.TEMPORARILY_WITHHELD

    def __init__(self, message: str = "", *, retryable: bool = True) -> None:
        super().__init__(message, retryable=retryable)


class DefinitiveRejection(RechargeError):
    """Provider or validator definitively rejected the request before execution."""

    default_outcome = DeliveryOutcome.PERMANENTLY_REJECTED

    def __init__(self, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


class DeliveryUncertain(RechargeError):
    """A request may have been accepted; do not automatically repeat it."""

    default_outcome = DeliveryOutcome.UNCERTAIN

    def __init__(self, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


class UnsupportedCapability(RechargeError, ValueError):
    """Operation is not supported by this provider or target kind."""

    default_outcome = DeliveryOutcome.PERMANENTLY_REJECTED

    def __init__(self, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


def classify_execution_error(exc: BaseException) -> DeliveryOutcome:
    """Map an execution exception to its canonical ``DeliveryOutcome``."""
    if isinstance(exc, DeliveryUncertain):
        return DeliveryOutcome.UNCERTAIN
    if isinstance(exc, RechargeError):
        if exc.retryable is True:
            return DeliveryOutcome.TEMPORARILY_WITHHELD
        if exc.retryable is False:
            return DeliveryOutcome.PERMANENTLY_REJECTED
        return exc.default_outcome
    retryable = getattr(exc, "retryable", None)
    if retryable is False:
        return DeliveryOutcome.PERMANENTLY_REJECTED
    return DeliveryOutcome.TEMPORARILY_WITHHELD
