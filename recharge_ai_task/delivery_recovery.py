"""Explicit recovery helpers for uncertain external deliveries.

Uncertain delivery records are never cleared by quota resets or automatic
retries.  Callers must identify one exact target and one exact idempotency key
before resolving a record.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .config import PROVIDER_LABELS
from .storage.idempotency import IdempotencyRecord, IdempotencyStore


@dataclass(frozen=True)
class UncertainDelivery:
    """User-facing projection of one unresolved delivery record."""

    record: IdempotencyRecord
    title: str
    provider: str
    action: str
    target: object | None = None
    remaining_count: int = 1

    @property
    def time_text(self) -> str:
        return datetime.fromtimestamp(self.record.created_at, timezone.utc).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    @property
    def status_text(self) -> str:
        return "Delivery needs confirmation"

    @property
    def provider_label(self) -> str:
        return PROVIDER_LABELS.get(self.provider, self.provider.title())

    @property
    def action_label(self) -> str:
        return {"prompt": "Message", "goal": "Goal"}.get(self.action, self.action.title())

    @property
    def evidence_text(self) -> str:
        return self.record.detail or "The provider did not confirm whether the operation was accepted."


def unresolved_deliveries(targets, *, store: IdempotencyStore | None = None) -> list[UncertainDelivery]:
    """Load unresolved records for many targets with one database read."""
    db = store or IdempotencyStore()
    targets_by_key = {target.key: target for target in targets}
    records = [r for r in db.list_records(state="uncertain") if r.session_key in targets_by_key]
    records.sort(key=lambda r: (r.session_key, r.created_at, r.idempotency_key))
    counts = {}
    for record in records:
        counts[record.session_key] = counts.get(record.session_key, 0) + 1
    result = []
    seen = set()
    for record in records:
        if record.session_key not in seen:
            target = targets_by_key[record.session_key]
            result.append(UncertainDelivery(record, target.title, target.provider, record.action, target, counts[record.session_key]))
            seen.add(record.session_key)
    return result


def unresolved_delivery(target, *, store: IdempotencyStore | None = None) -> UncertainDelivery | None:
    """Return the oldest unresolved record for ``target``, if present."""
    records = unresolved_deliveries([target], store=store)
    return records[0] if records else None


def resolve_delivery(
    delivery: UncertainDelivery,
    resolution: str,
    *,
    evidence: str,
    store: IdempotencyStore | None = None,
) -> IdempotencyRecord:
    """Resolve exactly ``delivery`` through the supported idempotency API."""
    if not evidence.strip():
        raise ValueError("Recovery evidence is required")
    return (store or IdempotencyStore()).resolve_uncertain(
        delivery.record.idempotency_key,
        resolution=resolution,
        detail=evidence.strip(),
    )


def recovery_status(target, *, store: IdempotencyStore | None = None) -> tuple[str, str]:
    """Return a compact status suitable for a target row or tooltip."""
    delivery = unresolved_delivery(target, store=store)
    if delivery is None:
        return "", ""
    return delivery.status_text, (
        f"{delivery.provider_label} {delivery.action_label} for {delivery.title} needs confirmation "
        f"(created {delivery.time_text}). {delivery.evidence_text} "
        + (f"Review this oldest operation first; {delivery.remaining_count - 1} more remain. "
           if delivery.remaining_count > 1 else "")
        + "Quota count resets do not resolve delivery uncertainty."
    )


def user_facing_uncertain_detail(detail: str) -> str:
    """Hide raw idempotency keys from the main delivery result."""
    text = str(detail or "")
    if text.startswith("Unresolved uncertain "):
        return "Delivery needs confirmation. Review delivery before sending again."
    return text
