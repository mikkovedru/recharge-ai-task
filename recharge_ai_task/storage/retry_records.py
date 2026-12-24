"""Durable retry records and failure classification for no-quota monitor recovery."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import Enum
import hashlib
from pathlib import Path
import re
import sqlite3
import time

from ..domain.outcomes import DeliveryOutcome
from ..domain.timeouts import BackoffPolicy, DEFAULT_BACKOFF
from ..parser import parse_duration
from .database import open_recharge_db, recharge_db_path, unified_transaction

_RETRY_HINT_RE = re.compile(
    r"(?:try again|please retry|retry|resets?|available again)\s+(?:in|after)\s+([^.,;\r\n]+)",
    re.IGNORECASE,
)

_AUTH_MARKERS = (
    "unauthorized",
    "forbidden",
    "authentication",
    "not authenticated",
    "not logged in",
    "please login",
    "re-login",
    "sign in",
    "invalid api key",
    "invalid_api_key",
    "invalid token",
    "token expired",
    "credential",
    "permission denied",
    "401",
    "403",
)
_RATE_LIMIT_MARKERS = ("rate limit", "rate_limit", "rate-limit", "too many requests", "429")
_QUOTA_MARKERS = (
    "quota",
    "usage limit",
    "usage_limit",
    "resource exhausted",
    "resource_exhausted",
    "capacity",
    "exhausted",
    "billing",
)
_NETWORK_MARKERS = (
    "timeout",
    "timed out",
    "connection",
    "network",
    "dns",
    "unreachable",
    "socket",
    "eof",
    "reset by peer",
    "502",
    "503",
    "504",
)
_TRANSIENT_MARKERS = ("temporarily", "busy", "unavailable", "locked", "try again")


class FailureCategory(str, Enum):
    """Normalized failure classification driving retry eligibility and backoff."""

    QUOTA = "quota"
    RATE_LIMIT = "rate_limit"
    NETWORK = "network"
    AUTH = "auth"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class RetryRecord:
    """Persisted retry state for one monitored target's latest failure incident."""

    target_key: str
    provider: str
    profile: str
    failure_id: str
    failure_category: FailureCategory
    attempt_count: int
    next_attempt_at: float
    provider_retry_hint: float | None
    last_outcome: str
    eligible: bool
    detail: str
    updated_at: float


def make_failure_id(
    target_key: str,
    *,
    last_active_at: float | int | None,
    error_signature: str = "",
) -> str:
    """Derive a stable incident ID from target identity, failure timestamp, and error signature."""
    payload = f"{target_key}|{last_active_at}|{error_signature.strip().lower()}"
    digest = hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{last_active_at}:{digest}"


def classify_failure(
    detail: str,
    *,
    outcome: DeliveryOutcome | None = None,
) -> tuple[FailureCategory, float | None]:
    """Classify a failure message and extract any provider retry-after hint in seconds."""
    text = str(detail or "")
    lowered = text.lower()

    hint_seconds: float | None = None
    for match in _RETRY_HINT_RE.finditer(text):
        candidate = match.group(1).strip()
        try:
            delta = parse_duration(candidate)
        except ValueError:
            continue
        seconds = float(delta.total_seconds())
        if seconds > 0:
            hint_seconds = seconds
            break

    if any(marker in lowered for marker in _AUTH_MARKERS):
        return FailureCategory.AUTH, hint_seconds
    if any(marker in lowered for marker in _RATE_LIMIT_MARKERS):
        return FailureCategory.RATE_LIMIT, hint_seconds
    if any(marker in lowered for marker in _QUOTA_MARKERS):
        return FailureCategory.QUOTA, hint_seconds
    if any(marker in lowered for marker in _NETWORK_MARKERS):
        return FailureCategory.NETWORK, hint_seconds
    if any(marker in lowered for marker in _TRANSIENT_MARKERS) or outcome is DeliveryOutcome.TEMPORARILY_WITHHELD:
        return FailureCategory.TRANSIENT, hint_seconds
    return FailureCategory.UNKNOWN, hint_seconds


def _row_to_record(row: sqlite3.Row) -> RetryRecord:
    raw_cat = row["failure_category"] or "unknown"
    try:
        category = FailureCategory(raw_cat)
    except ValueError:
        category = FailureCategory.UNKNOWN
    return RetryRecord(
        target_key=row["target_key"],
        provider=row["provider"],
        profile=row["profile"] or "",
        failure_id=row["failure_id"],
        failure_category=category,
        attempt_count=int(row["attempt_count"]),
        next_attempt_at=float(row["next_attempt_at"]),
        provider_retry_hint=(
            float(row["provider_retry_hint"])
            if row["provider_retry_hint"] is not None
            else None
        ),
        last_outcome=row["last_outcome"] or "",
        eligible=bool(row["eligible"]),
        detail=row["detail"] or "",
        updated_at=float(row["updated_at"]),
    )


class RetryStore:
    """SQLite-backed durable retry tracking in ``recharge.sqlite``."""

    def __init__(self, path: Path | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else recharge_db_path()

    def get(self, target_key: str) -> RetryRecord | None:
        with closing(open_recharge_db(self.path)) as db:
            row = db.execute(
                "SELECT * FROM retry_records WHERE target_key=?",
                (target_key,),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def list_records(self, provider: str | None = None) -> list[RetryRecord]:
        with closing(open_recharge_db(self.path)) as db:
            if provider is not None:
                rows = db.execute(
                    "SELECT * FROM retry_records WHERE provider=? ORDER BY updated_at ASC, target_key ASC",
                    (provider,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM retry_records ORDER BY updated_at ASC, target_key ASC"
                ).fetchall()
            return [_row_to_record(row) for row in rows]

    def is_eligible(
        self,
        target_key: str,
        *,
        failure_id: str,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Return ``(allowed, reason)`` for attempting recovery on ``failure_id``."""
        record = self.get(target_key)
        if record is None or record.failure_id != failure_id:
            return True, "new failure incident"
        if not record.eligible:
            reason = record.last_outcome or record.failure_category.value
            return False, f"ineligible ({reason})"
        now_ts = float(time.time() if now is None else now)
        if now_ts < record.next_attempt_at:
            remaining = record.next_attempt_at - now_ts
            return False, f"backoff ({remaining:.1f}s remaining)"
        return True, "retry due"

    def record_attempt(
        self,
        target_key: str,
        *,
        provider: str,
        profile: str = "",
        failure_id: str,
        outcome: DeliveryOutcome | str,
        detail: str = "",
        backoff: BackoffPolicy = DEFAULT_BACKOFF,
        now: float | None = None,
    ) -> RetryRecord:
        """Persist one delivery attempt outcome, updating backoff and eligibility."""
        outcome_enum = outcome if isinstance(outcome, DeliveryOutcome) else DeliveryOutcome(outcome)
        category, hint = classify_failure(detail, outcome=outcome_enum)
        now_ts = float(time.time() if now is None else now)

        non_retryable = outcome_enum in (
            DeliveryOutcome.ACCEPTED,
            DeliveryOutcome.ALREADY_SATISFIED,
            DeliveryOutcome.PERMANENTLY_REJECTED,
            DeliveryOutcome.UNCERTAIN,
        ) or category is FailureCategory.AUTH

        with unified_transaction(self.path) as db:
            existing = db.execute(
                "SELECT failure_id, attempt_count FROM retry_records WHERE target_key=?",
                (target_key,),
            ).fetchone()
            prior_attempts = (
                int(existing["attempt_count"])
                if existing is not None and existing["failure_id"] == failure_id
                else 0
            )
            attempt_count = prior_attempts + 1
            if non_retryable:
                eligible = False
                next_attempt_at = 0.0
            else:
                eligible = True
                delay = backoff.delay_for(max(0, attempt_count - 1), hint_seconds=hint)
                next_attempt_at = now_ts + delay

            db.execute(
                "INSERT OR REPLACE INTO retry_records("
                "target_key, provider, profile, failure_id, failure_category, "
                "attempt_count, next_attempt_at, provider_retry_hint, "
                "last_outcome, eligible, detail, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    target_key,
                    provider,
                    profile or "",
                    failure_id,
                    category.value,
                    attempt_count,
                    next_attempt_at,
                    hint,
                    outcome_enum.value,
                    int(eligible),
                    str(detail or "")[:4000],
                    now_ts,
                ),
            )
            saved = db.execute(
                "SELECT * FROM retry_records WHERE target_key=?",
                (target_key,),
            ).fetchone()
            return _row_to_record(saved)

    def clear(self, target_key: str) -> None:
        with unified_transaction(self.path) as db:
            db.execute("DELETE FROM retry_records WHERE target_key=?", (target_key,))
