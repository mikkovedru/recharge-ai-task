"""Quota-aware scheduled ping configuration, SQLite persistence, and scheduling."""

from __future__ import annotations

import colorsys
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path

from .config import PROVIDER_SHORT_NAMES, PROVIDERS, config_dir
from .fs_security import ensure_private_sqlite, is_sqlite_initialized, mark_sqlite_initialized
from .model_options import ANTIGRAVITY_QUOTA_GROUPS, antigravity_model_quota_group
from .storage.database import has_store_or_legacy_file, open_recharge_db, recharge_db_path

_SCHEMA_VERSION = 1
_PINGS_STORE_TAG = "pings"
from .quota import Quota, RateWindow, active_quota_windows

PING_MODES = ("auto_weekly", "auto_5h", "specific_time")
PING_MODE_LABELS = {
    "auto_weekly": "Auto weekly",
    "auto_5h": "Auto 5h",
    "specific_time": "Specific time",
}
SPECIFIC_REPEAT_KINDS = ("weekly", "daily", "once")
DEFAULT_PING_MESSAGE = "Reply with only: ok"
DEFAULT_DELAY_SECONDS = 15
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
QUOTA_TRACKED_PROVIDERS = frozenset({"codex", "claude", "muse", "antigravity"})
VALID_LAST_STATUSES = frozenset({"", "ok", "started", "skipped", "error", "running"})

PING_COLOR_PRESETS: tuple[tuple[str, str, str, str], ...] = (
    ("blue", "Blue", "#1a73e8", "#64b5f6"),
    ("teal", "Teal", "#00796b", "#4db6ac"),
    ("purple", "Purple", "#7b1fa2", "#ba68c8"),
    ("amber", "Amber", "#b26a00", "#ffb74d"),
    ("green", "Green", "#137333", "#73d99b"),
    ("coral", "Coral", "#c62828", "#ff8a80"),
    ("indigo", "Indigo", "#3949ab", "#7986cb"),
    ("slate", "Slate", "#546e7a", "#90a4ae"),
)
DEFAULT_MODE_COLORS = {
    "auto_weekly": "#1a73e8",
    "auto_5h": "#00796b",
    "specific_time": "#7b1fa2",
}

_PRESET_PAIR_BY_HEX: dict[str, tuple[str, str]] = {}
for _preset_id, _preset_name, _light_hex, _dark_hex in PING_COLOR_PRESETS:
    _PRESET_PAIR_BY_HEX[_light_hex.lower()] = (_light_hex.lower(), _dark_hex.lower())
    _PRESET_PAIR_BY_HEX[_dark_hex.lower()] = (_light_hex.lower(), _dark_hex.lower())

_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")
_ONCE_AT_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})$")


def normalize_hex_color(value: str, fallback: str = "#1a73e8") -> str:
    """Validate and normalize a `#rgb` or `#rrggbb` color string to lowercase `#rrggbb`."""
    if isinstance(value, str):
        match = _HEX_COLOR_RE.match(value.strip())
        if match:
            digits = match.group(1).lower()
            if len(digits) == 3:
                digits = "".join(ch * 2 for ch in digits)
            return f"#{digits}"
    if isinstance(fallback, str) and fallback != value:
        fb_match = _HEX_COLOR_RE.match(fallback.strip())
        if fb_match:
            digits = fb_match.group(1).lower()
            if len(digits) == 3:
                digits = "".join(ch * 2 for ch in digits)
            return f"#{digits}"
    return "#1a73e8"


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    norm = normalize_hex_color(hex_color)
    return int(norm[1:3], 16), int(norm[3:5], 16), int(norm[5:7], 16)


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02x}{max(0, min(255, g)):02x}{max(0, min(255, b)):02x}"


def _relative_luminance(r: int, g: int, b: int) -> float:
    def _channel(value: int) -> float:
        srgb = value / 255.0
        return srgb / 12.92 if srgb <= 0.04045 else ((srgb + 0.055) / 1.055) ** 2.4

    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def _hls_to_rgb_ints(h: float, l: float, s: float) -> tuple[int, int, int]:
    rf, gf, bf = colorsys.hls_to_rgb(h, l, s)
    return round(rf * 255), round(gf * 255), round(bf * 255)


def resolve_display_color(hex_color: str, dark: bool = False) -> str:
    """Return a theme-appropriate display color for presets or custom hex colors."""
    norm = normalize_hex_color(hex_color)
    preset = _PRESET_PAIR_BY_HEX.get(norm)
    if preset is not None:
        return preset[1] if dark else preset[0]

    r, g, b = _hex_to_rgb(norm)
    lum = _relative_luminance(r, g, b)
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)

    if dark and lum < 0.24:
        low, high = l, 0.90
        for _ in range(20):
            mid = (low + high) / 2.0
            mr, mg, mb = _hls_to_rgb_ints(h, mid, s)
            if _relative_luminance(mr, mg, mb) >= 0.24:
                high = mid
            else:
                low = mid
        return _rgb_to_hex(*_hls_to_rgb_ints(h, high, s))

    if not dark and lum > 0.32:
        low, high = 0.08, l
        for _ in range(20):
            mid = (low + high) / 2.0
            mr, mg, mb = _hls_to_rgb_ints(h, mid, s)
            if _relative_luminance(mr, mg, mb) <= 0.32:
                low = mid
            else:
                high = mid
        return _rgb_to_hex(*_hls_to_rgb_ints(h, low, s))

    return norm


def contrast_foreground(hex_color: str) -> str:
    """Choose `#ffffff` or `#111111` for maximum WCAG contrast against `hex_color`."""
    r, g, b = _hex_to_rgb(hex_color)
    lum = _relative_luminance(r, g, b)
    dark_lum = _relative_luminance(0x11, 0x11, 0x11)
    white_contrast = 1.05 / (lum + 0.05)
    dark_contrast = (lum + 0.05) / (dark_lum + 0.05)
    return "#ffffff" if white_contrast >= dark_contrast else "#111111"


def _clamp_delay(delay_seconds: int) -> int:
    return max(0, min(3600, int(delay_seconds)))


def _parse_hhmm(value: str, field_name: str = "Time") -> tuple[int, int]:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be in HH:MM format.")
    match = _HHMM_RE.match(value.strip())
    if not match:
        raise ValueError(f"{field_name} must be in 24-hour HH:MM format (got {value!r}).")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{field_name} must be between 00:00 and 23:59 (got {value!r}).")
    return hour, minute


def _ts_to_dt(ts: float, tz: tzinfo | None = None) -> datetime:
    if tz is None:
        return datetime.fromtimestamp(ts).astimezone()
    return datetime.fromtimestamp(ts, tz=tz)


def _local_dt(day: date, hour: int, minute: int, tz: tzinfo | None = None) -> datetime:
    if tz is None:
        return datetime(day.year, day.month, day.day, hour, minute).astimezone()
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)


def _parse_once_at(value: str, tz: tzinfo | None = None) -> float:
    if not isinstance(value, str):
        raise ValueError("One-time ping date must be in YYYY-MM-DD HH:MM format.")
    match = _ONCE_AT_RE.match(value.strip())
    if not match:
        raise ValueError(f"One-time ping date must be in YYYY-MM-DD HH:MM format (got {value!r}).")
    year, month, day_num, hour, minute = (int(g) for g in match.groups())
    try:
        day = date(year, month, day_num)
    except ValueError as exc:
        raise ValueError(f"Invalid one-time ping date {value!r}: {exc}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"One-time ping time must be between 00:00 and 23:59 (got {value!r}).")
    return _local_dt(day, hour, minute, tz).timestamp()


def _is_valid_weekday(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 6


@dataclass(frozen=True)
class PingConfig:
    id: str
    provider: str
    label: str = ""
    mode: str = "auto_weekly"
    enabled: bool = True
    color: str = ""
    schedule_kind: str = "weekly"
    time_of_day: str = "08:00"
    weekdays: tuple[int, ...] = (0,)
    once_at: str = ""
    active_hours_enabled: bool = False
    active_start: str = "07:00"
    active_end: str = "23:00"
    delay_seconds: int = DEFAULT_DELAY_SECONDS
    skip_if_active: bool = True
    message: str = DEFAULT_PING_MESSAGE
    model: str = ""
    effort: str = ""
    profile: str = ""
    quota_group: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    last_ping_at: float | None = None
    last_status: str = ""
    last_detail: str = ""
    next_run_at: float | None = None
    ping_count: int = 0
    consecutive_errors: int = 0

    def effective_color(self) -> str:
        """Return the normalized color, falling back to the mode default."""
        fallback = DEFAULT_MODE_COLORS.get(self.mode, "#1a73e8")
        return normalize_hex_color(self.color, fallback=fallback) if self.color else fallback

    def schedule_badge(self) -> str:
        """Return a short human-readable schedule summary."""
        if self.mode == "auto_weekly":
            return "Weekly"
        if self.mode == "auto_5h":
            return "5h"
        if self.mode == "specific_time":
            if self.schedule_kind == "daily":
                return f"Daily {self.time_of_day}"
            if self.schedule_kind == "once":
                return f"Once {self.once_at}" if self.once_at else "Once"
            days = sorted({d for d in self.weekdays if _is_valid_weekday(d)})
            if days:
                return f"{', '.join(WEEKDAY_NAMES[d] for d in days)} {self.time_of_day}"
            return f"Weekly {self.time_of_day}"
        return PING_MODE_LABELS.get(self.mode, self.mode)

    def display_name(self) -> str:
        """Return the user label if set, otherwise provider name and schedule badge."""
        if self.label.strip():
            return self.label.strip()
        short = PROVIDER_SHORT_NAMES.get(self.provider, self.provider)
        group = self.quota_group.strip()
        if self.provider == "antigravity" and group:
            return f"{short} ({group}) · {self.schedule_badge()}"
        return f"{short} · {self.schedule_badge()}"

    def validate(self) -> None:
        """Raise ValueError with a clear message if configuration fields are invalid."""
        if not isinstance(self.provider, str) or self.provider not in PROVIDERS:
            raise ValueError(f"Unsupported provider: {self.provider!r}. Expected one of {', '.join(PROVIDERS)}.")
        if not isinstance(self.mode, str) or self.mode not in PING_MODES:
            raise ValueError(f"Unsupported ping mode: {self.mode!r}. Expected one of {', '.join(PING_MODES)}.")
        if not isinstance(self.schedule_kind, str) or self.schedule_kind not in SPECIFIC_REPEAT_KINDS:
            raise ValueError(
                f"Unsupported schedule kind: {self.schedule_kind!r}. Expected one of {', '.join(SPECIFIC_REPEAT_KINDS)}."
            )
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Ping message cannot be empty.")
        if "\0" in self.message:
            raise ValueError("Ping message cannot contain NUL characters.")
        if isinstance(self.delay_seconds, bool) or not isinstance(self.delay_seconds, int):
            raise ValueError("Delay seconds must be an integer.")
        if isinstance(self.ping_count, bool) or not isinstance(self.ping_count, int) or self.ping_count < 0:
            raise ValueError("Ping count must be a non-negative integer.")
        if (
            isinstance(self.consecutive_errors, bool)
            or not isinstance(self.consecutive_errors, int)
            or self.consecutive_errors < 0
        ):
            raise ValueError("Consecutive error count must be a non-negative integer.")
        if self.last_status not in VALID_LAST_STATUSES:
            raise ValueError(f"Unsupported ping status: {self.last_status!r}.")

        if self.mode == "specific_time" and self.schedule_kind in ("weekly", "daily"):
            _parse_hhmm(self.time_of_day, "Time of day")
        elif self.time_of_day:
            _parse_hhmm(self.time_of_day, "Time of day")

        if self.mode == "specific_time" and self.schedule_kind == "weekly":
            if not self.weekdays:
                raise ValueError("Select at least one weekday for a weekly specific-time ping.")
            if any(not _is_valid_weekday(d) for d in self.weekdays):
                raise ValueError("Weekdays must be integers between 0 (Mon) and 6 (Sun).")
        elif any(not _is_valid_weekday(d) for d in self.weekdays):
            raise ValueError("Weekdays must be integers between 0 (Mon) and 6 (Sun).")

        if self.mode == "specific_time" and self.schedule_kind == "once":
            _parse_once_at(self.once_at)
        elif self.once_at:
            _parse_once_at(self.once_at)

        if self.active_hours_enabled:
            _parse_hhmm(self.active_start, "Active hours start")
            _parse_hhmm(self.active_end, "Active hours end")
        else:
            if self.active_start:
                _parse_hhmm(self.active_start, "Active hours start")
            if self.active_end:
                _parse_hhmm(self.active_end, "Active hours end")

        group = self.quota_group.strip()
        model = self.model.strip()
        if self.provider == "antigravity" and group in ANTIGRAVITY_QUOTA_GROUPS and model:
            detected = antigravity_model_quota_group(model)
            if detected and detected != group:
                raise ValueError(
                    f"Antigravity model '{model}' belongs to the {detected} quota pool, "
                    f"which conflicts with selected quota group '{group}'."
                )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS pings (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    color TEXT NOT NULL DEFAULT '',
    schedule_kind TEXT NOT NULL DEFAULT 'weekly',
    time_of_day TEXT NOT NULL DEFAULT '08:00',
    weekdays TEXT NOT NULL DEFAULT '[0]',
    once_at TEXT NOT NULL DEFAULT '',
    active_hours_enabled INTEGER NOT NULL DEFAULT 0,
    active_start TEXT NOT NULL DEFAULT '07:00',
    active_end TEXT NOT NULL DEFAULT '23:00',
    delay_seconds INTEGER NOT NULL DEFAULT 15,
    skip_if_active INTEGER NOT NULL DEFAULT 1,
    message TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '',
    quota_group TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_ping_at REAL,
    last_status TEXT NOT NULL DEFAULT '',
    last_detail TEXT NOT NULL DEFAULT '',
    next_run_at REAL,
    ping_count INTEGER NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0
)
"""


def _row_to_ping(row: sqlite3.Row) -> PingConfig:
    raw_days = json.loads(row["weekdays"] or "[]")
    weekdays = tuple(sorted({int(d) for d in raw_days if _is_valid_weekday(d)}))
    return PingConfig(
        id=row["id"],
        provider=row["provider"],
        label=row["label"] or "",
        mode=row["mode"],
        enabled=bool(row["enabled"]),
        color=row["color"] or "",
        schedule_kind=row["schedule_kind"] or "weekly",
        time_of_day=row["time_of_day"] or "08:00",
        weekdays=weekdays,
        once_at=row["once_at"] or "",
        active_hours_enabled=bool(row["active_hours_enabled"]),
        active_start=row["active_start"] or "07:00",
        active_end=row["active_end"] or "23:00",
        delay_seconds=_clamp_delay(row["delay_seconds"]),
        skip_if_active=bool(row["skip_if_active"]),
        message=row["message"],
        model=row["model"] or "",
        effort=row["effort"] or "",
        profile=row["profile"] or "",
        quota_group=row["quota_group"] or "",
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        last_ping_at=float(row["last_ping_at"]) if row["last_ping_at"] is not None else None,
        last_status=row["last_status"] or "",
        last_detail=row["last_detail"] or "",
        next_run_at=float(row["next_run_at"]) if row["next_run_at"] is not None else None,
        ping_count=int(row["ping_count"]),
        consecutive_errors=int(row["consecutive_errors"]),
    )


class PingStore:
    """SQLite-backed store for independent quota ping configurations."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return recharge_db_path()

    def _connect(self) -> sqlite3.Connection:
        db_path = self.path
        if self._explicit_path is None or db_path.name == "recharge.sqlite":
            return open_recharge_db(db_path, timeout=5.0)
        if is_sqlite_initialized(_PINGS_STORE_TAG, db_path):
            conn = sqlite3.connect(db_path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        ensure_private_sqlite(db_path)
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            if conn.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if conn.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
                        conn.execute(_SCHEMA)
                        conn.execute("CREATE INDEX IF NOT EXISTS idx_pings_provider ON pings(provider, created_at)")
                        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
        except BaseException:
            conn.close()
            raise
        ensure_private_sqlite(db_path)
        mark_sqlite_initialized(_PINGS_STORE_TAG, db_path)
        return conn

    def _store_exists(self) -> bool:
        if self._explicit_path is None or self.path.name == "recharge.sqlite":
            return has_store_or_legacy_file(self.path, legacy_names=("pings.sqlite",))
        return self.path.exists()

    def list_pings(self, provider: str | None = None, enabled_only: bool = False) -> list[PingConfig]:
        if not self._store_exists():
            return []
        clauses: list[str] = []
        params: list[object] = []
        if provider is not None:
            clauses.append("provider=?")
            params.append(provider)
        if enabled_only:
            clauses.append("enabled=1")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT * FROM pings{where} ORDER BY created_at ASC, id ASC", params).fetchall()
            return [_row_to_ping(row) for row in rows]

    def get(self, ping_id: str) -> PingConfig | None:
        if not self._store_exists():
            return None
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM pings WHERE id=?", (ping_id,)).fetchone()
            return _row_to_ping(row) if row is not None else None

    def save(self, ping: PingConfig) -> PingConfig:
        ping.validate()
        ping_id = ping.id.strip() if isinstance(ping.id, str) and ping.id.strip() else str(uuid.uuid4())
        color = ping.effective_color()
        weekdays = sorted({d for d in ping.weekdays if _is_valid_weekday(d)})
        delay_seconds = _clamp_delay(ping.delay_seconds)
        now = time.time()

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT created_at FROM pings WHERE id=?", (ping_id,)).fetchone()
            if ping.created_at > 0:
                created_at = float(ping.created_at)
            elif existing is not None:
                created_at = float(existing["created_at"])
            else:
                created_at = now
            updated_at = now

            values = (
                ping_id,
                ping.provider,
                ping.label.strip(),
                ping.mode,
                1 if ping.enabled else 0,
                color,
                ping.schedule_kind,
                ping.time_of_day.strip(),
                json.dumps(weekdays),
                ping.once_at.strip(),
                1 if ping.active_hours_enabled else 0,
                ping.active_start.strip(),
                ping.active_end.strip(),
                delay_seconds,
                1 if ping.skip_if_active else 0,
                ping.message,
                ping.model.strip(),
                ping.effort.strip(),
                ping.profile.strip(),
                ping.quota_group.strip(),
                created_at,
                updated_at,
                float(ping.last_ping_at) if ping.last_ping_at is not None else None,
                ping.last_status,
                ping.last_detail[:4000],
                float(ping.next_run_at) if ping.next_run_at is not None else None,
                ping.ping_count,
                ping.consecutive_errors,
            )
            db.execute(
                """INSERT INTO pings (
                    id, provider, label, mode, enabled, color, schedule_kind, time_of_day,
                    weekdays, once_at, active_hours_enabled, active_start, active_end,
                    delay_seconds, skip_if_active, message, model, effort, profile, quota_group,
                    created_at, updated_at, last_ping_at, last_status, last_detail,
                    next_run_at, ping_count, consecutive_errors
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    provider=excluded.provider,
                    label=excluded.label,
                    mode=excluded.mode,
                    enabled=excluded.enabled,
                    color=excluded.color,
                    schedule_kind=excluded.schedule_kind,
                    time_of_day=excluded.time_of_day,
                    weekdays=excluded.weekdays,
                    once_at=excluded.once_at,
                    active_hours_enabled=excluded.active_hours_enabled,
                    active_start=excluded.active_start,
                    active_end=excluded.active_end,
                    delay_seconds=excluded.delay_seconds,
                    skip_if_active=excluded.skip_if_active,
                    message=excluded.message,
                    model=excluded.model,
                    effort=excluded.effort,
                    profile=excluded.profile,
                    quota_group=excluded.quota_group,
                    created_at=excluded.created_at,
                    updated_at=excluded.updated_at,
                    last_ping_at=excluded.last_ping_at,
                    last_status=excluded.last_status,
                    last_detail=excluded.last_detail,
                    next_run_at=excluded.next_run_at,
                    ping_count=excluded.ping_count,
                    consecutive_errors=excluded.consecutive_errors
                """,
                values,
            )
            row = db.execute("SELECT * FROM pings WHERE id=?", (ping_id,)).fetchone()
            return _row_to_ping(row)

    def delete(self, ping_id: str) -> bool:
        if not self.path.exists():
            return False
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("DELETE FROM pings WHERE id=?", (ping_id,))
            return cursor.rowcount > 0

    def set_enabled(self, ping_id: str, enabled: bool) -> PingConfig | None:
        if not self.path.exists():
            return None
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE pings SET enabled=?, updated_at=? WHERE id=?",
                (1 if enabled else 0, now, ping_id),
            )
            if cursor.rowcount == 0:
                return None
            row = db.execute("SELECT * FROM pings WHERE id=?", (ping_id,)).fetchone()
            return _row_to_ping(row) if row is not None else None

    def set_all_enabled(self, enabled: bool, provider: str | None = None) -> int:
        if not self.path.exists():
            return 0
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if provider is not None:
                cursor = db.execute(
                    "UPDATE pings SET enabled=?, updated_at=? WHERE provider=?",
                    (1 if enabled else 0, now, provider),
                )
            else:
                cursor = db.execute(
                    "UPDATE pings SET enabled=?, updated_at=?",
                    (1 if enabled else 0, now),
                )
            return cursor.rowcount

    def mark_running(self, ping_id: str, now: float | None = None) -> PingConfig | None:
        if not self.path.exists():
            return None
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE pings SET last_status='running', updated_at=? WHERE id=?",
                (ts, ping_id),
            )
            if cursor.rowcount == 0:
                return None
            row = db.execute("SELECT * FROM pings WHERE id=?", (ping_id,)).fetchone()
            return _row_to_ping(row) if row is not None else None

    def record_result(
        self,
        ping_id: str,
        *,
        status: str,
        detail: str = "",
        pinged_at: float | None = None,
        next_run_at: float | None = None,
        increment_count: bool = False,
        reset_errors: bool = False,
        increment_errors: bool = False,
        disable: bool = False,
    ) -> PingConfig | None:
        if status not in VALID_LAST_STATUSES:
            raise ValueError(f"Unsupported ping status: {status!r}.")
        if not self.path.exists():
            return None
        now = time.time()
        sets = ["last_status=?", "last_detail=?", "next_run_at=?", "updated_at=?"]
        params: list[object] = [
            status,
            str(detail)[:4000],
            float(next_run_at) if next_run_at is not None else None,
            now,
        ]
        if pinged_at is not None:
            sets.append("last_ping_at=?")
            params.append(float(pinged_at))
        if increment_count:
            sets.append("ping_count=ping_count+1")
        if reset_errors:
            sets.append("consecutive_errors=0")
        elif increment_errors:
            sets.append("consecutive_errors=consecutive_errors+1")
        if disable:
            sets.append("enabled=0")
        params.append(ping_id)

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(f"UPDATE pings SET {', '.join(sets)} WHERE id=?", params)
            if cursor.rowcount == 0:
                return None
            row = db.execute("SELECT * FROM pings WHERE id=?", (ping_id,)).fetchone()
            return _row_to_ping(row) if row is not None else None

    def update_next_run(self, ping_id: str, next_run_at: float | None) -> PingConfig | None:
        if not self.path.exists():
            return None
        new_value = float(next_run_at) if next_run_at is not None else None
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM pings WHERE id=?", (ping_id,)).fetchone()
            if row is None:
                return None
            current = float(row["next_run_at"]) if row["next_run_at"] is not None else None
            if current == new_value:
                return _row_to_ping(row)
            db.execute("UPDATE pings SET next_run_at=? WHERE id=?", (new_value, ping_id))
            updated = db.execute("SELECT * FROM pings WHERE id=?", (ping_id,)).fetchone()
            return _row_to_ping(updated) if updated is not None else None


def _filter_windows_by_group(windows: list[RateWindow], quota_group: str) -> list[RateWindow]:
    target = quota_group.strip().lower()
    if not target:
        return windows
    exact = [w for w in windows if (getattr(w, "group", "") or "").strip().lower() == target]
    if exact:
        return exact
    return [
        w for w in windows
        if target in (getattr(w, "group", "") or "").lower()
        or target in (getattr(w, "label", "") or "").lower()
    ]


def select_quota_window(quota: Quota | None, mode: str, quota_group: str = "") -> RateWindow | None:
    """Select the active quota window matching a ping mode and optional group."""
    if quota is None or mode not in ("auto_weekly", "auto_5h"):
        return None
    windows = _filter_windows_by_group(active_quota_windows(quota), quota_group)
    if not windows:
        return None
    if mode == "auto_weekly":
        candidates = [w for w in windows if w.window_duration_mins >= 1440]
        if not candidates:
            return None
        return max(candidates, key=lambda w: (abs(w.window_duration_mins - 10080) <= 60, w.window_duration_mins))
    candidates = [w for w in windows if 0 < w.window_duration_mins <= 600]
    if not candidates:
        return None
    return min(candidates, key=lambda w: (w.window_duration_mins != 300, abs(w.window_duration_mins - 300), w.window_duration_mins))


def _has_active_quota_window(quota: Quota | None, quota_group: str, now_ts: float) -> bool:
    if quota is None:
        return False
    windows = _filter_windows_by_group(active_quota_windows(quota), quota_group)
    return any(w.resets_at > now_ts for w in windows)


def in_active_hours(now_ts: float, start_hhmm: str, end_hhmm: str, tz: tzinfo | None = None) -> bool:
    """Return True if `now_ts` falls inside the half-open `[start, end)` local wall-clock window."""
    sh, sm = _parse_hhmm(start_hhmm, "Active hours start")
    eh, em = _parse_hhmm(end_hhmm, "Active hours end")
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return True
    dt = _ts_to_dt(now_ts, tz)
    cur_min = dt.hour * 60 + dt.minute
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def next_active_start(now_ts: float, start_hhmm: str, end_hhmm: str, tz: tzinfo | None = None) -> float:
    """Return `now_ts` if already inside active hours, otherwise the next start timestamp."""
    if in_active_hours(now_ts, start_hhmm, end_hhmm, tz=tz):
        return now_ts
    sh, sm = _parse_hhmm(start_hhmm, "Active hours start")
    dt = _ts_to_dt(now_ts, tz)
    candidate = _local_dt(dt.date(), sh, sm, tz).timestamp()
    if candidate > now_ts:
        return candidate
    return _local_dt(dt.date() + timedelta(days=1), sh, sm, tz).timestamp()


def next_specific_time(ping: PingConfig, after_ts: float, tz: tzinfo | None = None) -> float | None:
    """Compute the next wall-clock occurrence strictly after `after_ts` for a specific-time ping."""
    if ping.schedule_kind == "once":
        if not ping.once_at.strip():
            return None
        slot_ts = _parse_once_at(ping.once_at, tz=tz)
        return slot_ts if slot_ts > after_ts else None

    hour, minute = _parse_hhmm(ping.time_of_day, "Time of day")
    dt = _ts_to_dt(after_ts, tz)
    if ping.schedule_kind == "daily":
        candidate = _local_dt(dt.date(), hour, minute, tz).timestamp()
        if candidate > after_ts:
            return candidate
        return _local_dt(dt.date() + timedelta(days=1), hour, minute, tz).timestamp()

    days = {d for d in ping.weekdays if _is_valid_weekday(d)}
    if not days:
        return None
    for offset in range(8):
        day = dt.date() + timedelta(days=offset)
        if day.weekday() in days:
            candidate = _local_dt(day, hour, minute, tz).timestamp()
            if candidate > after_ts:
                return candidate
    return None


def _prev_specific_time(ping: PingConfig, at_or_before_ts: float, tz: tzinfo | None = None) -> float | None:
    hour, minute = _parse_hhmm(ping.time_of_day, "Time of day")
    dt = _ts_to_dt(at_or_before_ts, tz)
    if ping.schedule_kind == "daily":
        candidate = _local_dt(dt.date(), hour, minute, tz).timestamp()
        if candidate <= at_or_before_ts:
            return candidate
        return _local_dt(dt.date() - timedelta(days=1), hour, minute, tz).timestamp()

    days = {d for d in ping.weekdays if _is_valid_weekday(d)}
    if not days:
        return None
    for offset in range(8):
        day = dt.date() - timedelta(days=offset)
        if day.weekday() in days:
            candidate = _local_dt(day, hour, minute, tz).timestamp()
            if candidate <= at_or_before_ts:
                return candidate
    return None


@dataclass(frozen=True)
class PingDecision:
    due: bool
    next_run_at: float | None
    reason: str
    window_state: str


def evaluate_ping(
    ping: PingConfig,
    now_ts: float,
    quota: Quota | None = None,
    *,
    tz: tzinfo | None = None,
    min_cooldown: int = 90,
    missed_grace_seconds: int = 1800,
) -> PingDecision:
    """Evaluate whether a ping should fire at `now_ts` and when it should next run."""
    if not ping.enabled:
        return PingDecision(due=False, next_run_at=None, reason="Paused", window_state="paused")

    if ping.consecutive_errors > 0 and ping.last_ping_at is not None:
        backoff_seconds = min(900, 60 * (2 ** (ping.consecutive_errors - 1)))
        retry_at = ping.last_ping_at + backoff_seconds
        if now_ts < retry_at:
            return PingDecision(
                due=False,
                next_run_at=retry_at,
                reason=f"Backing off after {ping.consecutive_errors} error(s)",
                window_state="backoff",
            )

    delay = _clamp_delay(ping.delay_seconds)
    active_hours = ping.mode == "auto_5h" and ping.active_hours_enabled
    window = (
        select_quota_window(quota, ping.mode, ping.quota_group)
        if ping.mode in ("auto_weekly", "auto_5h") and ping.provider in QUOTA_TRACKED_PROVIDERS
        else None
    )

    def _window_target_ts(base_reset: int) -> float:
        target = float(base_reset + delay)
        if active_hours and not in_active_hours(target, ping.active_start, ping.active_end, tz=tz):
            target = next_active_start(target, ping.active_start, ping.active_end, tz=tz)
        return target

    if (
        ping.last_ping_at is not None
        and ping.last_status in ("ok", "started")
        and (now_ts - ping.last_ping_at) < min_cooldown
    ):
        if ping.mode == "specific_time":
            if ping.schedule_kind == "once":
                if not ping.once_at.strip():
                    return PingDecision(
                        due=False,
                        next_run_at=None,
                        reason="No one-time date configured",
                        window_state="completed",
                    )
                slot_ts = _parse_once_at(ping.once_at, tz=tz)
                if slot_ts > now_ts:
                    return PingDecision(
                        due=False,
                        next_run_at=slot_ts,
                        reason="Waiting for scheduled one-time ping",
                        window_state="scheduled",
                    )
                return PingDecision(
                    due=False,
                    next_run_at=None,
                    reason="One-time ping completed",
                    window_state="completed",
                )
            next_slot = next_specific_time(ping, now_ts, tz=tz)
            return PingDecision(
                due=False,
                next_run_at=next_slot,
                reason="Waiting for quota refresh after recent ping",
                window_state="scheduled",
            )
        if window is not None and window.resets_at > now_ts:
            return PingDecision(
                due=False,
                next_run_at=_window_target_ts(window.resets_at),
                reason="Quota window active",
                window_state="active",
            )
        return PingDecision(
            due=False,
            next_run_at=ping.last_ping_at + min_cooldown,
            reason="Waiting for quota refresh after recent ping",
            window_state="active",
        )

    if ping.mode in ("auto_weekly", "auto_5h"):
        if active_hours and not in_active_hours(now_ts, ping.active_start, ping.active_end, tz=tz):
            resume_at = next_active_start(now_ts, ping.active_start, ping.active_end, tz=tz)
            return PingDecision(
                due=False,
                next_run_at=resume_at,
                reason=f"Outside active hours ({ping.active_start}–{ping.active_end})",
                window_state="scheduled",
            )

        if window is not None:
            if window.resets_at == 0 and window.used_percent == 0:
                return PingDecision(
                    due=True,
                    next_run_at=now_ts,
                    reason="Quota window not started",
                    window_state="unstarted",
                )
            if window.resets_at > now_ts:
                return PingDecision(
                    due=False,
                    next_run_at=_window_target_ts(window.resets_at),
                    reason="Quota window active",
                    window_state="active",
                )
            if 0 < window.resets_at <= now_ts:
                target_ts = float(window.resets_at + delay)
                if now_ts >= target_ts:
                    return PingDecision(
                        due=True,
                        next_run_at=now_ts,
                        reason="Quota window expired",
                        window_state="expired",
                    )
                if active_hours and not in_active_hours(target_ts, ping.active_start, ping.active_end, tz=tz):
                    target_ts = next_active_start(target_ts, ping.active_start, ping.active_end, tz=tz)
                return PingDecision(
                    due=False,
                    next_run_at=target_ts,
                    reason=f"Waiting {delay}s after quota reset",
                    window_state="expired",
                )

        interval = 7 * 86400 if ping.mode == "auto_weekly" else 5 * 3600
        if ping.last_ping_at is None:
            return PingDecision(
                due=True,
                next_run_at=now_ts,
                reason="No prior ping recorded",
                window_state="interval",
            )
        target_ts = float(ping.last_ping_at + interval + delay)
        if now_ts >= target_ts:
            return PingDecision(
                due=True,
                next_run_at=now_ts,
                reason="Ping interval elapsed",
                window_state="interval",
            )
        if active_hours and not in_active_hours(target_ts, ping.active_start, ping.active_end, tz=tz):
            target_ts = next_active_start(target_ts, ping.active_start, ping.active_end, tz=tz)
        return PingDecision(
            due=False,
            next_run_at=target_ts,
            reason="Waiting for next interval",
            window_state="interval",
        )

    if ping.schedule_kind == "once":
        if not ping.once_at.strip():
            return PingDecision(
                due=False,
                next_run_at=None,
                reason="No one-time date configured",
                window_state="completed",
            )
        slot_ts = _parse_once_at(ping.once_at, tz=tz)
        if ping.last_ping_at is not None and ping.last_ping_at >= slot_ts:
            return PingDecision(
                due=False,
                next_run_at=None,
                reason="One-time ping completed",
                window_state="completed",
            )
        if slot_ts <= now_ts:
            if (now_ts - slot_ts) <= missed_grace_seconds:
                if ping.skip_if_active and _has_active_quota_window(quota, ping.quota_group, now_ts):
                    return PingDecision(
                        due=False,
                        next_run_at=None,
                        reason="Quota timer already active",
                        window_state="active",
                    )
                return PingDecision(
                    due=True,
                    next_run_at=None,
                    reason="Scheduled one-time ping reached",
                    window_state="scheduled",
                )
            return PingDecision(
                due=False,
                next_run_at=None,
                reason="One-time ping missed grace window",
                window_state="completed",
            )
        return PingDecision(
            due=False,
            next_run_at=slot_ts,
            reason="Waiting for scheduled one-time ping",
            window_state="scheduled",
        )

    prev_slot = _prev_specific_time(ping, now_ts, tz=tz)
    next_slot = next_specific_time(ping, now_ts, tz=tz)
    if (
        prev_slot is not None
        and (now_ts - prev_slot) <= missed_grace_seconds
        and (ping.last_ping_at is None or ping.last_ping_at < prev_slot)
    ):
        if ping.skip_if_active and _has_active_quota_window(quota, ping.quota_group, now_ts):
            return PingDecision(
                due=False,
                next_run_at=next_slot,
                reason="Quota timer already active",
                window_state="active",
            )
        return PingDecision(
            due=True,
            next_run_at=next_slot,
            reason="Scheduled time reached",
            window_state="scheduled",
        )
    return PingDecision(
        due=False,
        next_run_at=next_slot,
        reason="Waiting for scheduled time",
        window_state="scheduled",
    )


def format_countdown(seconds: float | None) -> str:
    """Format a duration in seconds as a concise countdown string."""
    if seconds is None:
        return ""
    secs = int(seconds)
    if secs <= 0:
        return "now"
    if secs < 60:
        return f"{secs}s"
    mins, _ = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m"
    hours, rem_mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h {rem_mins}m" if rem_mins else f"{hours}h"
    days, rem_hours = divmod(hours, 24)
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"
