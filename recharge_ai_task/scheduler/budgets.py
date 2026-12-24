"""Advanced message-delivery budgets, quiet hours, quota reserve, and target priority.

Note: all numeric limits in this module count **message delivery events**
(dispatched continuation prompts/goals), NOT LLM token estimates.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
import datetime as dt
import math
import os
from pathlib import Path
import sqlite3
import stat
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..quota import active_quota_windows
from ..storage.database import recharge_db_path, unified_transaction
from ..targets import Target

_SECONDS_PER_DAY = 86400.0
_SECONDS_PER_WEEK = 7.0 * _SECONDS_PER_DAY


def _require_non_negative_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an integer >= 0, got {value!r}")
    return value


def _require_optional_non_negative_int(name: str, value: object) -> int | None:
    if value is None:
        return None
    return _require_non_negative_int(name, value)


def _validate_timezone(timezone: object) -> str:
    if not isinstance(timezone, str) or not timezone.strip():
        raise ValueError(f"timezone must be a non-empty string, got {timezone!r}")
    tz_name = timezone.strip()
    if tz_name.lower() == "local":
        return "local"
    if tz_name.upper() == "UTC":
        return "UTC"
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown timezone: {tz_name!r}") from exc
    return tz_name


def _normalize_named_int_pairs(
    name: str,
    raw: object,
    *,
    allow_negative: bool = False,
) -> tuple[tuple[str, int], ...]:
    if raw is None:
        return ()
    if isinstance(raw, Mapping):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        items = []
        for entry in raw:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise ValueError(f"{name} entries must be (key, int) pairs, got {entry!r}")
            items.append((entry[0], entry[1]))
    else:
        raise ValueError(f"{name} must be a mapping or sequence of pairs, got {type(raw).__name__}")
    normalized: dict[str, int] = {}
    for raw_key, raw_val in items:
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError(f"{name} keys must be non-empty strings, got {raw_key!r}")
        if isinstance(raw_val, bool) or not isinstance(raw_val, int):
            raise ValueError(f"{name}[{raw_key!r}] must be an integer, got {raw_val!r}")
        if not allow_negative and raw_val < 0:
            raise ValueError(f"{name}[{raw_key!r}] must be >= 0, got {raw_val!r}")
        normalized[raw_key.strip()] = raw_val
    return tuple(sorted(normalized.items()))


def _resolve_config_root(root: Path | None) -> Path:
    if root is not None:
        return Path(root)
    from .._migration import environment_value

    explicit = environment_value("CONFIG_DIR")
    return Path(explicit).expanduser() if explicit else Path.home() / ".recharge-ai-task"


@dataclass(frozen=True)
class QuietHoursWindow:
    """Daily quiet-hours window during which automatic deliveries are withheld.

    Supports daytime windows (``start_hour < end_hour``, e.g. ``9..17``) and
    overnight wrap-around windows (``start_hour > end_hour``, e.g. ``22..7``).
    When ``start_hour == end_hour``, the window is treated as disabled (empty).
    """

    start_hour: int
    end_hour: int
    timezone: str = "UTC"

    def __post_init__(self) -> None:
        for field_name in ("start_hour", "end_hour"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 23):
                raise ValueError(f"{field_name} must be an integer in 0..23, got {value!r}")
        normalized_tz = _validate_timezone(self.timezone)
        if normalized_tz != self.timezone:
            object.__setattr__(self, "timezone", normalized_tz)

    def _tzinfo(self) -> dt.tzinfo:
        if self.timezone.lower() == "local":
            return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
        if self.timezone.upper() == "UTC":
            return dt.timezone.utc
        return ZoneInfo(self.timezone)

    def is_quiet(self, now: float | None = None) -> bool:
        if self.start_hour == self.end_hour:
            return False
        ts = time.time() if now is None else float(now)
        hour = dt.datetime.fromtimestamp(ts, tz=self._tzinfo()).hour
        if self.start_hour < self.end_hour:
            return self.start_hour <= hour < self.end_hour
        return hour >= self.start_hour or hour < self.end_hour

    def next_active_at(self, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        if not self.is_quiet(ts):
            return ts
        tz = self._tzinfo()
        current = dt.datetime.fromtimestamp(ts, tz=tz)
        if self.start_hour < self.end_hour or current.hour < self.end_hour:
            end_dt = current.replace(hour=self.end_hour, minute=0, second=0, microsecond=0)
        else:
            end_dt = (current + dt.timedelta(days=1)).replace(
                hour=self.end_hour, minute=0, second=0, microsecond=0
            )
        return end_dt.timestamp()

    def to_dict(self) -> dict[str, int | str]:
        return {
            "start_hour": self.start_hour,
            "end_hour": self.end_hour,
            "timezone": self.timezone,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | QuietHoursWindow | None) -> QuietHoursWindow | None:
        if data is None:
            return None
        if isinstance(data, QuietHoursWindow):
            return data
        if not isinstance(data, Mapping):
            raise ValueError("quiet_hours must be a JSON object")
        return cls(
            start_hour=data["start_hour"],  # type: ignore[arg-type]
            end_hour=data["end_hour"],  # type: ignore[arg-type]
            timezone=data.get("timezone", "UTC"),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class BudgetPolicy:
    """Message-delivery budget and scheduling policy (distinct from token estimates)."""

    per_reset_messages: int | None = None
    daily_messages: int | None = None
    weekly_messages: int | None = None
    per_project_daily_messages: tuple[tuple[str, int], ...] = ()
    quota_reserve_percent: float = 0.0
    quiet_hours: QuietHoursWindow | None = None
    max_retries: int | None = None
    max_concurrency: int | None = None
    target_priorities: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "per_reset_messages",
            _require_optional_non_negative_int("per_reset_messages", self.per_reset_messages),
        )
        object.__setattr__(
            self,
            "daily_messages",
            _require_optional_non_negative_int("daily_messages", self.daily_messages),
        )
        object.__setattr__(
            self,
            "weekly_messages",
            _require_optional_non_negative_int("weekly_messages", self.weekly_messages),
        )
        object.__setattr__(
            self,
            "per_project_daily_messages",
            _normalize_named_int_pairs(
                "per_project_daily_messages",
                self.per_project_daily_messages,
                allow_negative=False,
            ),
        )
        if isinstance(self.quota_reserve_percent, bool) or not isinstance(
            self.quota_reserve_percent, (int, float)
        ):
            raise ValueError(
                f"quota_reserve_percent must be a number in 0..100, got {self.quota_reserve_percent!r}"
            )
        reserve = float(self.quota_reserve_percent)
        if not math.isfinite(reserve) or not (0.0 <= reserve <= 100.0):
            raise ValueError(
                f"quota_reserve_percent must be between 0.0 and 100.0, got {self.quota_reserve_percent!r}"
            )
        object.__setattr__(self, "quota_reserve_percent", reserve)
        if self.quiet_hours is not None:
            object.__setattr__(self, "quiet_hours", QuietHoursWindow.from_dict(self.quiet_hours))
        object.__setattr__(
            self,
            "max_retries",
            _require_optional_non_negative_int("max_retries", self.max_retries),
        )
        if self.max_concurrency is not None:
            if isinstance(self.max_concurrency, bool) or not isinstance(self.max_concurrency, int):
                raise ValueError(
                    f"max_concurrency must be an integer or None, got {self.max_concurrency!r}"
                )
            object.__setattr__(self, "max_concurrency", max(1, min(4, self.max_concurrency)))
        object.__setattr__(
            self,
            "target_priorities",
            _normalize_named_int_pairs(
                "target_priorities",
                self.target_priorities,
                allow_negative=True,
            ),
        )

    @property
    def is_default(self) -> bool:
        return (
            self.per_reset_messages is None
            and self.daily_messages is None
            and self.weekly_messages is None
            and not self.per_project_daily_messages
            and self.quota_reserve_percent == 0.0
            and self.quiet_hours is None
            and self.max_retries is None
            and self.max_concurrency is None
            and not self.target_priorities
        )

    def project_daily_limit(self, project_name: str) -> int | None:
        key = str(project_name or "").strip()
        if not key:
            return None
        for name, limit in self.per_project_daily_messages:
            if name == key:
                return limit
        return None

    def priority_for(self, target: Target) -> int:
        lookup = dict(self.target_priorities)
        if target.key in lookup:
            return lookup[target.key]
        if target.tracking_key and target.tracking_key in lookup:
            return lookup[target.tracking_key]
        return 0

    def to_dict(self) -> dict[str, object]:
        return {
            "per_reset_messages": self.per_reset_messages,
            "daily_messages": self.daily_messages,
            "weekly_messages": self.weekly_messages,
            "per_project_daily_messages": dict(self.per_project_daily_messages),
            "quota_reserve_percent": self.quota_reserve_percent,
            "quiet_hours": self.quiet_hours.to_dict() if self.quiet_hours is not None else None,
            "max_retries": self.max_retries,
            "max_concurrency": self.max_concurrency,
            "target_priorities": dict(self.target_priorities),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | BudgetPolicy | None) -> BudgetPolicy:
        if data is None:
            return cls()
        if isinstance(data, BudgetPolicy):
            return data
        if not isinstance(data, Mapping):
            raise ValueError("budget_policy must be a JSON object")
        return cls(
            per_reset_messages=data.get("per_reset_messages"),  # type: ignore[arg-type]
            daily_messages=data.get("daily_messages"),  # type: ignore[arg-type]
            weekly_messages=data.get("weekly_messages"),  # type: ignore[arg-type]
            per_project_daily_messages=_normalize_named_int_pairs(
                "per_project_daily_messages",
                data.get("per_project_daily_messages"),
                allow_negative=False,
            ),
            quota_reserve_percent=data.get("quota_reserve_percent", 0.0),  # type: ignore[arg-type]
            quiet_hours=QuietHoursWindow.from_dict(data.get("quiet_hours")),  # type: ignore[arg-type]
            max_retries=data.get("max_retries"),  # type: ignore[arg-type]
            max_concurrency=data.get("max_concurrency"),  # type: ignore[arg-type]
            target_priorities=_normalize_named_int_pairs(
                "target_priorities",
                data.get("target_priorities"),
                allow_negative=True,
            ),
        )


@dataclass(frozen=True)
class BudgetDecision:
    """Outcome of evaluating :class:`BudgetPolicy` for one automatic delivery."""

    allowed: bool
    reason: str = ""
    detail: str = ""
    next_eligible_at: float | None = None


def quota_remaining_percent(quota: object) -> float | None:
    """Return the lowest remaining percentage across active windows of ``quota``."""
    if quota is None:
        return None
    if bool(getattr(quota, "unlimited_credits", False)):
        return 100.0
    try:
        windows = active_quota_windows(quota)
    except AttributeError:
        return None
    if not windows:
        return None
    return min(float(w.remaining_percent) for w in windows)


def record_budget_event(
    *,
    target: Target,
    action: str = "prompt",
    reset_cycle: str = "",
    created_at: float | None = None,
    conn: sqlite3.Connection | None = None,
    root: Path | None = None,
) -> int:
    """Persist one message-delivery event for durable budget window accounting."""
    ts = time.time() if created_at is None else float(created_at)
    params = (
        ts,
        str(target.provider or ""),
        str(target.instance or ""),
        str(target.project_name or "").strip(),
        str(target.key),
        str(action or "prompt"),
        str(reset_cycle or ""),
    )
    sql = (
        "INSERT INTO budget_events(created_at, provider, profile, project_name, "
        "target_key, action, reset_cycle) VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    if conn is not None:
        return int(conn.execute(sql, params).lastrowid)
    with unified_transaction(recharge_db_path(root)) as tx:
        return int(tx.execute(sql, params).lastrowid)


def count_delivered_messages(
    *,
    since: float = 0.0,
    provider: str | None = None,
    project_name: str | None = None,
    reset_cycle: str | None = None,
    root: Path | None = None,
) -> int:
    """Count recorded message-delivery events matching the provided filters."""
    db_path = _resolve_config_root(root) / "recharge.sqlite"
    try:
        st = os.lstat(db_path)
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return 0

    clauses = ["created_at >= ?"]
    params: list[object] = [float(since)]
    if provider is not None:
        clauses.append("provider = ?")
        params.append(str(provider))
    if project_name is not None:
        clauses.append("project_name = ?")
        params.append(str(project_name).strip())
    if reset_cycle is not None:
        clauses.append("reset_cycle = ?")
        params.append(str(reset_cycle))
    query = f"SELECT COUNT(*) FROM budget_events WHERE {' AND '.join(clauses)}"
    uri = f"file:{quote(str(db_path), safe='/')}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.execute("PRAGMA busy_timeout=1000")
            row = conn.execute(query, params).fetchone()
            return int(row[0]) if row is not None else 0
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise


def evaluate_budget(
    policy: BudgetPolicy,
    *,
    target: Target,
    quota_remaining_percent: float | None = None,
    reset_cycle: str = "",
    attempt_count: int = 0,
    now: float | None = None,
    root: Path | None = None,
    pending_reset: int = 0,
    pending_daily: int = 0,
    pending_weekly: int = 0,
    pending_project_daily: int = 0,
) -> BudgetDecision:
    """Evaluate all configured delivery-budget constraints for ``target``."""
    ts = time.time() if now is None else float(now)

    if policy.quiet_hours is not None and policy.quiet_hours.is_quiet(ts):
        qh = policy.quiet_hours
        return BudgetDecision(
            allowed=False,
            reason="quiet_hours",
            detail=(
                f"Automatic delivery withheld during quiet hours "
                f"({qh.start_hour:02d}:00-{qh.end_hour:02d}:00 {qh.timezone})."
            ),
            next_eligible_at=qh.next_active_at(ts),
        )

    if policy.max_retries is not None and attempt_count >= policy.max_retries:
        return BudgetDecision(
            allowed=False,
            reason="max_retries",
            detail=f"Retry limit reached ({attempt_count}/{policy.max_retries} attempts).",
        )

    if (
        policy.quota_reserve_percent > 0.0
        and quota_remaining_percent is not None
        and quota_remaining_percent <= policy.quota_reserve_percent
    ):
        return BudgetDecision(
            allowed=False,
            reason="quota_reserve",
            detail=(
                f"Remaining quota ({quota_remaining_percent:.1f}%) is at or below "
                f"the reserve threshold ({policy.quota_reserve_percent:.1f}%)."
            ),
        )

    if policy.per_reset_messages is not None and reset_cycle:
        used_reset = (
            count_delivered_messages(
                since=0.0,
                provider=target.provider,
                reset_cycle=reset_cycle,
                root=root,
            )
            + max(0, pending_reset)
        )
        if used_reset >= policy.per_reset_messages:
            return BudgetDecision(
                allowed=False,
                reason="per_reset_limit",
                detail=(
                    f"Per-reset message budget reached "
                    f"({used_reset}/{policy.per_reset_messages})."
                ),
            )

    if policy.daily_messages is not None:
        used_daily = (
            count_delivered_messages(since=ts - _SECONDS_PER_DAY, root=root)
            + max(0, pending_daily)
        )
        if used_daily >= policy.daily_messages:
            return BudgetDecision(
                allowed=False,
                reason="daily_limit",
                detail=f"Daily message budget reached ({used_daily}/{policy.daily_messages}).",
            )

    if policy.weekly_messages is not None:
        used_weekly = (
            count_delivered_messages(since=ts - _SECONDS_PER_WEEK, root=root)
            + max(0, pending_weekly)
        )
        if used_weekly >= policy.weekly_messages:
            return BudgetDecision(
                allowed=False,
                reason="weekly_limit",
                detail=f"Weekly message budget reached ({used_weekly}/{policy.weekly_messages}).",
            )

    project = str(target.project_name or "").strip()
    project_limit = policy.project_daily_limit(project) if project else None
    if project_limit is not None:
        used_project = (
            count_delivered_messages(
                since=ts - _SECONDS_PER_DAY,
                project_name=project,
                root=root,
            )
            + max(0, pending_project_daily)
        )
        if used_project >= project_limit:
            return BudgetDecision(
                allowed=False,
                reason="project_daily_limit",
                detail=(
                    f"Daily message budget for project '{project}' reached "
                    f"({used_project}/{project_limit})."
                ),
            )

    return BudgetDecision(allowed=True)


def sort_targets_by_priority(
    targets: Sequence[Target],
    policy: BudgetPolicy,
) -> list[Target]:
    """Return targets stably sorted by descending priority (default priority 0)."""
    return sorted(targets, key=lambda target: -policy.priority_for(target))
