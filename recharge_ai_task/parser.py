"""Parse quota and rate-limit signals from terminal output."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import math
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Complete ANSI/ECMA-48 escape sequences (7-bit ESC and 8-bit C1 forms).
# Order matters: string-terminated sequences (OSC, DCS, SOS, PM, APC) must
# match before generic ESC final-byte sequences.
ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"  # OSC (7-bit)
    r"|\x9d[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"  # OSC (8-bit)
    r"|\x1b[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c)"  # DCS/SOS/PM/APC (7-bit)
    r"|[\x90\x98\x9e\x9f][^\x1b\x9c]*(?:\x1b\\|\x9c)"  # DCS/SOS/PM/APC (8-bit)
    r"|\x1b\[[0-?]*[ -/]*[@-~]"  # CSI (7-bit)
    r"|\x9b[0-?]*[ -/]*[@-~]"  # CSI (8-bit)
    r"|\x1b[ -/]+[@-~]"  # Charset / multi-byte ESC sequences (e.g. ESC ( B)
    r"|\x1b[@-Z\\-_]"  # 2-byte ESC sequences
)

_MAX_PENDING_ESCAPE = 4096
_CSI_ERASE_LINE_RE = re.compile(r"^(?:\x1b\[|\x9b)([012]?)K$")
_STRING_INTRO_CHARS = frozenset("]PX^_")
_C1_STRING_INTROS = frozenset("\x9d\x90\x98\x9e\x9f")
_C1_CSI = "\x9b"

LIMIT_MARKERS = (
    "you've hit your usage limit",
    "you’ve hit your usage limit",
    "usage limit",
    "rate limit",
    "usage limit exceeded",
    "rate_limit_reached",
)

# Kept for backward compatibility with any callers importing these regexes.
LIMIT_AT_RE = re.compile(
    r"(?:you[’']ve hit your usage limit|usage limit|rate limit)[^\r\n]*"
    r"try again\s+at\s+([^\r\n]+)",
    re.IGNORECASE,
)

LIMIT_IN_RE = re.compile(
    r"(?:you[’']ve hit your usage limit|usage limit|rate limit)[^\r\n]*"
    r"try again\s+in\s+([^\r\n]+)",
    re.IGNORECASE,
)

DURATION_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*"
    r"(weeks?|w|days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![a-zA-Z])",
    re.IGNORECASE,
)

_DURATION_BODY_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)?\s*"
    r"(?:weeks?|w|days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![a-zA-Z])"
    r"(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*))*?"
    r"\d+(?:\.\d+)?\s*"
    r"(?:weeks?|w|days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![a-zA-Z])\s*$",
    re.IGNORECASE,
)

ORDINAL_RE = re.compile(r"(?<=\d)(st|nd|rd|th)\b", re.IGNORECASE)

_BOX_PREFIX_CHARS = " \t│┃║╭╮╰╯─━═├┤┬┴┼⎿■●✖✗×⚠!"
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_COMMENT_RE = re.compile(r"^(?://|/\*|\*\s|#\s)")
_BANNER_PREFIX_RE = re.compile(
    r"^(?:(?:(?:api|stream|fatal|agent loop|turn)\s+)?(?:error|failed)|warning)"
    r"(?:\s*\(\s*\d{3}\s*\))?:\s*",
    re.IGNORECASE,
)
_QUOTED_LINE_RE = re.compile(r'^(?:"[^"]*"|\'[^\']*\'|`[^`]*`)$')
_PROSE_FRAME_RE = re.compile(
    r"^(?:for example|e\.g\.|example:|note:|tip:|docs?:|documentation:|"
    r"when (?:you|a|the)|if (?:you|a|the)|see (?:the |docs)|"
    r"explain\b|simulate\b|the docs\b|the message\b|error message:|such as\b)",
    re.IGNORECASE,
)
_CHROME_FOOTER_RE = re.compile(
    r"^(?:[›❯$%#]?|esc to (?:exit|cancel).*|press (?:enter|return|esc|ctrl\+[a-z]).*|"
    r"ctrl\+[a-z].*|visit https?://\S+.*|learn more.*|upgrade\b.*|"
    r"purchase more credits\b.*|subscribe to continue\b.*|"
    r"to continue\b.*|this turn stopped\b.*|you can continue\b.*|"
    r"status:\s*waiting.*|retry(?:ing)?\?)$",
    re.IGNORECASE,
)

_RESET_CLAUSE_RE = re.compile(
    r"(?P<verb>try again|please retry|retry|resets?|will reset|available again)"
    r"\s+(?P<prep>at|in|after)\s+"
    r"(?P<value>[^\r\n;·]+?)"
    r"(?=\s*(?:,\s*(?:or\s+)?|\s+or\s+)?(?:try again|please retry|retry|resets?|will reset|available again)\s+(?:at|in|after)\b|[\r\n;·]|$)",
    re.IGNORECASE,
)
_BARE_RESETS_TIME_RE = re.compile(
    r"(?<!\w)(?P<verb>resets?)\s+(?P<value>(?:[A-Z][a-z]{2,8}\s+\d{1,2}(?:,\s*\d{4})?(?:\s+at|\s*,)?\s+)?"
    r"\d{1,2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?(?:\s*\([^)]+\)|\s+[A-Za-z_]+/[A-Za-z_+/]+|\s+(?:UTC|GMT|Z|[+-]\d{2}:?\d{2}))?)",
    re.IGNORECASE,
)

# Provider-specific stopped-by-quota signatures (anchored after banner prefix).
_PROVIDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "codex",
        re.compile(
            r"^(?:you[’']ve hit your usage limit|usage limit exceeded|rate_limit_reached)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "claude",
        re.compile(
            r"^(?:you[’']ve hit your (?:session |weekly |5[- ]hour |five[- ]hour )?limit\b"
            r"|usage limit reached\s*·\s*limit resets?\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "muse",
        re.compile(
            r"^(?:subscription (?:usage )?limit reached|tier[_ ]limit|"
            r"usage limit (?:reached|exceeded))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "opencode",
        re.compile(
            r"^(?:free usage limit(?: has been)? reached\b|"
            r"(?:rate limit (?:reached|exceeded)|quota (?:exceeded|exhausted|reached)|"
            r"too many requests)\s*[;,])",
            re.IGNORECASE,
        ),
    ),
    (
        "gemini",
        re.compile(
            r"^(?:individual quota reached|usage limit reached for \S+|"
            r"you have exhausted your capacity(?: on this model)?|"
            r"resource[ _-]+exhausted)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "antigravity",
        re.compile(
            r"^(?:individual quota reached|quota (?:exhausted|exceeded|reached)|"
            r"you have exhausted your capacity(?: on this model)?|"
            r"resource[ _-]+exhausted)\b",
            re.IGNORECASE,
        ),
    ),
)

_GENERIC_BANNER_RE = re.compile(
    r"^(?:you[’']ve hit your (?:usage |rate )?limit|"
    r"(?:usage|rate|quota|weekly|5[- ]hour|five[- ]hour)[ _-]limit"
    r"(?:\s+(?:reached|exceeded|exhausted))?|"
    r"rate[ _-]?limited|"
    r"quota\s+(?:exceeded|exhausted|reached))\b",
    re.IGNORECASE,
)

_CLAUDE_NATIVE_OWNED_RE = re.compile(
    r"^(?:continuing (?:automatically|shortly)|automatic continue cancelled)\b",
    re.IGNORECASE,
)

_STRUCTURED_LIMIT_TOKENS = frozenset({
    "rate_limit_reached",
    "rate_limit_exceeded",
    "rate_limit_error",
    "usage_limit_reached",
    "usage_limit_exceeded",
    "quota_exceeded",
    "quota_exhausted",
    "quota_reached",
    "resource_exhausted",
    "too_many_requests",
    "freeusagelimit",
    "free_usage_limit",
    "tier_limit",
    "subscription_limit_reached",
    "subscription_usage_limit_reached",
})
_STRUCTURED_REJECT_STATUSES = frozenset({
    "rejected", "blocked", "limited", "exceeded", "reached", "exhausted",
})
_STRUCTURED_ALLOWED_STATUSES = frozenset({
    "allowed", "allowed_warning", "ok", "recovered", "available",
})

_ISO_TIMESTAMP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(Z|[+-]\d{2}:?\d{2})?$",
    re.IGNORECASE,
)
_TRAILING_TZ_RE = re.compile(
    r"\s*(?:\((?P<paren>[^)]+)\)|"
    r"(?P<offset>(?:UTC|GMT)[+-]\d{1,2}(?::?\d{2})?|[+-]\d{2}:?\d{2})|"
    r"(?P<fixed>UTC|GMT|Z)|"
    r"(?P<iana>[A-Za-z_]+/[A-Za-z_+-]+(?:/[A-Za-z_+-]+)?))\s*$",
    re.IGNORECASE,
)
_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)
_AMPM_NORM_RE = re.compile(r"\b([ap])\.m\.?", re.IGNORECASE)
_MERIDIEM_SPACING_RE = re.compile(r"(?<=\d)([ap]m)\b", re.IGNORECASE)
_RETRY_DELAY_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*s$", re.IGNORECASE)

_SOURCE_PRIORITY = {
    "generic_banner": 1,
    "provider_banner": 2,
    "structured_event": 3,
}


@dataclass(frozen=True)
class LimitEvent:
    """Structured representation of a detected quota/rate-limit signal."""

    reset_at: int | None
    raw: str
    provider: str | None
    source: str
    signature: str
    line_index: int
    native_owned: bool = False


def strip_ansi(text: str) -> str:
    """Remove complete ANSI/ECMA-48 escape sequences (CSI, OSC, DCS, ESC)."""
    return ANSI_RE.sub("", text)


def _consume_escape_prefix(text: str, pos: int) -> tuple[str | None, int]:
    """Classify an escape sequence starting at ``pos``.

    Returns ``(token_or_None, end_pos)`` where:
    - ``token_or_None == ""`` means a complete sequence was consumed and skipped.
    - ``token_or_None == None`` means the sequence is incomplete at EOF.
    - Otherwise ``token_or_None`` is a CSI line-erase command (``"erase:0|1|2"``).
    """
    n = len(text)
    ch = text[pos]

    if ch in _C1_STRING_INTROS:
        idx = pos + 1
        while idx < n:
            c = text[idx]
            if c == "\x07" and ch == "\x9d":
                return "", idx + 1
            if c == "\x9c":
                return "", idx + 1
            if c == "\x1b":
                if idx + 1 >= n:
                    return None, pos
                if text[idx + 1] == "\\":
                    return "", idx + 2
            idx += 1
        return None, pos

    if ch == _C1_CSI:
        idx = pos + 1
        while idx < n and "0" <= text[idx] <= "?":
            idx += 1
        while idx < n and " " <= text[idx] <= "/":
            idx += 1
        if idx >= n:
            return None, pos
        final = text[idx]
        if "@" <= final <= "~":
            m = _CSI_ERASE_LINE_RE.match(text[pos : idx + 1])
            if m:
                return f"erase:{m.group(1) or '0'}", idx + 1
            return "", idx + 1
        # Malformed CSI: drop introducer and let following char process normally.
        return "", idx

    # 7-bit ESC sequence.
    if pos + 1 >= n:
        return None, pos
    nxt = text[pos + 1]

    if nxt in _STRING_INTRO_CHARS:
        idx = pos + 2
        while idx < n:
            c = text[idx]
            if c == "\x07" and nxt == "]":
                return "", idx + 1
            if c == "\x9c":
                return "", idx + 1
            if c == "\x1b":
                if idx + 1 >= n:
                    return None, pos
                if text[idx + 1] == "\\":
                    return "", idx + 2
            idx += 1
        return None, pos

    if nxt == "[":
        idx = pos + 2
        while idx < n and "0" <= text[idx] <= "?":
            idx += 1
        while idx < n and " " <= text[idx] <= "/":
            idx += 1
        if idx >= n:
            return None, pos
        final = text[idx]
        if "@" <= final <= "~":
            m = _CSI_ERASE_LINE_RE.match(text[pos : idx + 1])
            if m:
                return f"erase:{m.group(1) or '0'}", idx + 1
            return "", idx + 1
        return "", idx

    if " " <= nxt <= "/":
        idx = pos + 2
        while idx < n and " " <= text[idx] <= "/":
            idx += 1
        if idx >= n:
            return None, pos
        if "@" <= text[idx] <= "~":
            return "", idx + 1
        return "", idx

    if "@" <= nxt <= "_":
        return "", pos + 2

    # Unrecognized ESC prefix: discard only ESC.
    return "", pos + 1


class TerminalBuffer:
    """Streaming terminal sanitizer that buffers split escapes and handles CR overwrites."""

    def __init__(self, max_chars: int = 20000) -> None:
        self._max_chars = max_chars
        self._pending_escape = ""
        self._pending_cr = False
        self._history = ""
        self._current_line = ""
        self._col = 0

    @property
    def text(self) -> str:
        combined = self._history + self._current_line
        if len(combined) > self._max_chars:
            return combined[-self._max_chars :]
        return combined

    def reset(self) -> None:
        self._pending_escape = ""
        self._pending_cr = False
        self._history = ""
        self._current_line = ""
        self._col = 0

    def _write_text(self, segment: str) -> None:
        if not segment:
            return
        line = self._current_line
        col = self._col
        if col >= len(line):
            line += segment
            col = len(line)
        else:
            end = col + len(segment)
            line = line[:col] + segment + line[end:]
            col = end
        self._current_line = line
        self._col = col

    def _commit_line(self) -> None:
        self._history += self._current_line + "\n"
        self._current_line = ""
        self._col = 0
        self._trim()

    def _trim(self) -> None:
        total = len(self._history) + len(self._current_line)
        if total <= self._max_chars:
            return
        overflow = total - self._max_chars
        if overflow <= len(self._history):
            self._history = self._history[overflow:]
        else:
            cut_line = overflow - len(self._history)
            self._history = ""
            self._current_line = self._current_line[cut_line:]
            self._col = max(0, self._col - cut_line)

    def _apply_erase(self, mode: str) -> None:
        if mode == "0":
            self._current_line = self._current_line[: self._col]
        elif mode == "1":
            self._current_line = (" " * self._col) + self._current_line[self._col :]
        else:
            self._current_line = ""
            self._col = 0

    def feed(self, chunk: str) -> str:
        """Append ``chunk``, resolve complete escapes and overwrites, return bounded text."""
        if not chunk:
            return self.text
        data = self._pending_escape + chunk
        self._pending_escape = ""
        pos = 0
        n = len(data)

        while pos < n:
            ch = data[pos]
            if self._pending_cr:
                self._pending_cr = False
                if ch == "\n":
                    self._commit_line()
                    pos += 1
                    continue
                self._col = 0

            if ch == "\x1b" or ch in _C1_STRING_INTROS or ch == _C1_CSI:
                token, end_pos = _consume_escape_prefix(data, pos)
                if token is None:
                    pending = data[pos:]
                    if len(pending) <= _MAX_PENDING_ESCAPE:
                        self._pending_escape = pending
                    break
                if token.startswith("erase:"):
                    self._apply_erase(token[6:])
                pos = end_pos
                continue

            if ch == "\r":
                if pos + 1 >= n:
                    self._pending_cr = True
                    pos += 1
                elif data[pos + 1] == "\n":
                    self._commit_line()
                    pos += 2
                else:
                    self._col = 0
                    pos += 1
                continue

            if ch == "\n":
                self._commit_line()
                pos += 1
                continue

            if ch == "\b":
                self._col = max(0, self._col - 1)
                pos += 1
                continue

            if ch == "\x07":
                pos += 1
                continue

            start = pos
            while pos < n:
                c = data[pos]
                if c in "\x1b\r\n\b\x07" or c in _C1_STRING_INTROS or c == _C1_CSI:
                    break
                pos += 1
            self._write_text(data[start:pos])

        self._trim()
        return self.text


def parse_duration(text: str) -> dt.timedelta:
    """Parse a positive duration string like ``'4 hours 12 minutes'`` or ``'139h4m36s'``."""
    cleaned = strip_ansi(text).strip().rstrip(" .),;")
    if not cleaned or not _DURATION_BODY_RE.match(cleaned):
        raise ValueError(f"could not parse duration: {text!r}")
    total = dt.timedelta()
    for amount, unit in DURATION_RE.findall(cleaned):
        n = float(amount)
        unit = unit.lower()
        if unit in {"w", "week", "weeks"}:
            total += dt.timedelta(weeks=n)
        elif unit in {"d", "day", "days"}:
            total += dt.timedelta(days=n)
        elif unit in {"h", "hr", "hrs", "hour", "hours"}:
            total += dt.timedelta(hours=n)
        elif unit in {"m", "min", "mins", "minute", "minutes"}:
            total += dt.timedelta(minutes=n)
        elif unit in {"s", "sec", "secs", "second", "seconds"}:
            total += dt.timedelta(seconds=n)
    if total <= dt.timedelta(0):
        raise ValueError(f"duration must be positive: {text!r}")
    return total


def _parse_tz_token(token: str) -> dt.tzinfo:
    raw = token.strip()
    upper = raw.upper()
    if upper in {"Z", "UTC", "GMT"}:
        return dt.timezone.utc
    offset_match = _OFFSET_RE.match(raw)
    if offset_match:
        sign = 1 if offset_match.group(1) == "+" else -1
        hours = int(offset_match.group(2))
        minutes = int(offset_match.group(3) or "0")
        if hours > 23 or minutes > 59:
            raise ValueError(f"invalid UTC offset: {token!r}")
        return dt.timezone(dt.timedelta(hours=sign * hours, minutes=sign * minutes))
    try:
        return ZoneInfo(raw)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unrecognized timezone: {token!r}") from exc


def _resolve_local_datetime(naive: dt.datetime, tz: dt.tzinfo, now: dt.datetime, has_date: bool, has_year: bool) -> dt.datetime:
    """Attach ``tz`` and roll forward across midnight/year/DST fall-back accurately."""
    now_utc = now.astimezone(dt.timezone.utc)

    def _future_candidate(candidate_naive: dt.datetime) -> dt.datetime | None:
        first = candidate_naive.replace(tzinfo=tz, fold=0)
        first_utc = first.astimezone(dt.timezone.utc)
        if first_utc > now_utc:
            return first
        second = candidate_naive.replace(tzinfo=tz, fold=1)
        second_utc = second.astimezone(dt.timezone.utc)
        if second_utc != first_utc and second_utc > now_utc:
            return second
        return None

    if has_date and has_year:
        return naive.replace(tzinfo=tz, fold=0)

    resolved = _future_candidate(naive)
    if resolved is not None:
        return resolved

    if has_date and not has_year:
        try:
            rolled = naive.replace(year=naive.year + 1)
        except ValueError:
            # Handle Feb 29 rolling to a non-leap year.
            rolled = naive.replace(year=naive.year + 1, month=3, day=1)
        return rolled.replace(tzinfo=tz, fold=0)

    rolled = naive + dt.timedelta(days=1)
    return rolled.replace(tzinfo=tz, fold=0)


def parse_absolute_time(text: str, now: dt.datetime | None = None) -> dt.datetime:
    """Parse an absolute clock, dated, or ISO-8601 reset time with timezone/DST handling."""
    now = now or dt.datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    cleaned = strip_ansi(text).strip().rstrip(" .,;")
    while cleaned.endswith(")") and cleaned.count(")") > cleaned.count("("):
        cleaned = cleaned[:-1].rstrip(" .,;")
    if not cleaned:
        raise ValueError(f"could not parse absolute reset time: {text!r}")

    # Fast path for ISO-8601 timestamps (including nanosecond precision and Z/offsets).
    iso_match = _ISO_TIMESTAMP_RE.match(cleaned)
    if iso_match:
        date_part, hm_part, sec_part, frac_part, tz_part = iso_match.groups()
        iso_str = f"{date_part}T{hm_part}:{sec_part or '00'}"
        if frac_part:
            iso_str += "." + frac_part[:6].ljust(6, "0")
        parsed = dt.datetime.fromisoformat(iso_str)
        tz = _parse_tz_token(tz_part) if tz_part else now.tzinfo
        return parsed.replace(tzinfo=tz)

    target_tz: dt.tzinfo = now.tzinfo
    tz_match = _TRAILING_TZ_RE.search(cleaned)
    if tz_match:
        tz_token = next(g for g in tz_match.groups() if g is not None)
        target_tz = _parse_tz_token(tz_token)
        cleaned = cleaned[: tz_match.start()].strip().rstrip(" ,")

    cleaned = ORDINAL_RE.sub("", cleaned)
    cleaned = _AMPM_NORM_RE.sub(lambda m: m.group(1).upper() + "M", cleaned)
    cleaned = _MERIDIEM_SPACING_RE.sub(lambda m: " " + m.group(1).upper(), cleaned)
    cleaned = re.sub(r"\s+at\s+", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    now_in_zone = now.astimezone(target_tz)

    formats = [
        "%I:%M %p",
        "%I %p",
        "%H:%M:%S",
        "%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M %p",
        "%Y-%m-%d %I %p",
        "%b %d, %Y %I:%M %p",
        "%B %d, %Y %I:%M %p",
        "%b %d, %Y %H:%M",
        "%B %d, %Y %H:%M",
        "%b %d, %I:%M %p",
        "%B %d, %I:%M %p",
        "%b %d %I:%M %p",
        "%B %d %I:%M %p",
        "%b %d %I %p",
        "%B %d %I %p",
        "%b %d %H:%M",
        "%B %d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
    ]

    for fmt in formats:
        has_year = "%Y" in fmt
        has_date = any(tok in fmt for tok in ("%b", "%B", "%Y-%m-%d", "%Y/%m/%d"))
        try:
            if has_date and not has_year:
                # Parse with the target year so Feb 29 succeeds in leap years
                # instead of failing against strptime's default year 1900.
                parsed = dt.datetime.strptime(f"{now_in_zone.year} {cleaned}", f"%Y {fmt}")
            else:
                parsed = dt.datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        if not has_date:
            parsed = parsed.replace(year=now_in_zone.year, month=now_in_zone.month, day=now_in_zone.day)
        return _resolve_local_datetime(parsed, target_tz, now, has_date=has_date, has_year=has_year)

    raise ValueError(f"could not parse absolute reset time: {text!r}")


def _strip_box_prefix(line: str) -> str:
    return line.lstrip(_BOX_PREFIX_CHARS).rstrip(" │┃║\t")


def _extract_reset_from_text(
    text: str,
    now: dt.datetime,
    *,
    defer_incomplete_eol: bool = False,
) -> tuple[int, str] | None:
    """Return the newest readable reset timestamp and raw span from ``text``."""
    candidates: list[tuple[float, bool, str, int]] = []
    for match in _RESET_CLAUSE_RE.finditer(text):
        prep = match.group("prep").lower()
        value = match.group("value").strip().rstrip(" .,;")
        while value.endswith(")") and value.count(")") > value.count("("):
            value = value[:-1].rstrip(" .,;")
        if prep == "at":
            # Try sentence-bounded text first while keeping fallback for "p.m." or ISO fractional seconds.
            norm_val = _AMPM_NORM_RE.sub(lambda m: m.group(1).upper() + "M", value)
            trimmed = re.split(r"\.(?:\s|$)", norm_val, maxsplit=1)[0].strip().rstrip(" .,;")
            while trimmed.endswith(")") and trimmed.count(")") > trimmed.count("("):
                trimmed = trimmed[:-1].rstrip(" .,;")
            candidates.append((match.end(), True, trimmed, match.end()))
            if trimmed != value:
                candidates.append((match.end(), True, value, match.end()))
        else:
            # Stop duration extraction at sentence period (not decimal point) or commentary punctuation.
            trimmed = re.split(r"(?:\.(?!\d)|[,;()])", value, maxsplit=1)[0].strip()
            candidates.append((match.end(), False, trimmed, match.end()))
            if trimmed != value:
                candidates.append((match.end(), False, value, match.end()))
    for match in _BARE_RESETS_TIME_RE.finditer(text):
        value = match.group("value").strip().rstrip(" .,;")
        while value.endswith(")") and value.count(")") > value.count("("):
            value = value[:-1].rstrip(" .,;")
        # Lower tie-break priority than explicit "try again / resets at/in" clauses ending at same spot.
        candidates.append((match.end() - 0.5, True, value, match.end()))

    for _rank, absolute, raw, end_pos in sorted(candidates, key=lambda item: item[0], reverse=True):
        if defer_incomplete_eol and end_pos >= len(text) and text.rstrip() == text and not text.endswith((".", "!", ")")):
            # Mid-token streaming read (e.g. "2 h" before "ours." or "3:45" before " PM"): wait for delimiter.
            return None
        try:
            reset = parse_absolute_time(raw, now) if absolute else now + parse_duration(raw)
        except ValueError:
            continue
        return int(reset.timestamp()), raw
    return None


def _parse_structured_reset(payload: dict, now: dt.datetime) -> tuple[int, str] | None:
    """Extract a reset timestamp from a structured JSON quota/rate-limit object."""
    nested = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    sources = (payload, nested)

    for src in sources:
        for key in ("resets_at", "reset_at", "resetsAt", "resetAt"):
            value = src.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                ts = int(value // 1000) if value > 10_000_000_000 else int(value)
                return ts, str(value)
            if isinstance(value, str) and value.strip():
                try:
                    return int(parse_absolute_time(value, now).timestamp()), value.strip()
                except ValueError:
                    continue

    for src in sources:
        for key in ("retry_after_seconds", "retryAfterSeconds", "retry_after", "retryAfter"):
            value = src.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                return int((now + dt.timedelta(seconds=float(value))).timestamp()), f"{value}s"
            if isinstance(value, str) and value.strip():
                try:
                    return int((now + parse_duration(value)).timestamp()), value.strip()
                except ValueError:
                    continue

    details = nested.get("details") if isinstance(nested.get("details"), list) else payload.get("details")
    if isinstance(details, list):
        for item in details:
            if not isinstance(item, dict):
                continue
            delay = item.get("retryDelay")
            if isinstance(delay, str):
                m = _RETRY_DELAY_RE.match(delay.strip())
                if m and float(m.group(1)) > 0:
                    return int((now + dt.timedelta(seconds=float(m.group(1)))).timestamp()), delay.strip()
    return None


def _detect_structured_event(line: str, line_index: int, now: dt.datetime, provider: str | None) -> LimitEvent | None:
    stripped = line.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        payload = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None

    nested = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    ev_provider = str(payload.get("provider") or nested.get("provider") or "").strip().lower() or None
    if ev_provider is None:
        if payload.get("schemaVersion") == 1:
            ev_provider = "muse"
        elif str(nested.get("status") or payload.get("status") or "").upper() == "RESOURCE_EXHAUSTED":
            ev_provider = "gemini"

    if provider is not None and ev_provider is not None and ev_provider != provider.lower():
        return None

    status = str(payload.get("status") or nested.get("status") or "").strip().lower()
    if status in _STRUCTURED_ALLOWED_STATUSES:
        return None

    if payload.get("auto_continue") is True or status in {"continuing_automatically", "auto_continue_cancelled"}:
        return LimitEvent(
            reset_at=None,
            raw=stripped,
            provider=ev_provider,
            source="structured_event",
            signature=f"structured:native:{ev_provider}:{status}",
            line_index=line_index,
            native_owned=True,
        )

    tokens = {
        str(val).strip().lower()
        for val in (
            payload.get("type"),
            payload.get("event"),
            payload.get("code"),
            payload.get("reason"),
            payload.get("status"),
            nested.get("type"),
            nested.get("code"),
            nested.get("reason"),
            nested.get("status"),
        )
        if isinstance(val, str) and val.strip()
    }
    is_rate_limit_event = (
        payload.get("type") == "rate_limit_event" and status in _STRUCTURED_REJECT_STATUSES
    )
    is_429_quota = (
        (payload.get("code") == 429 or nested.get("code") == 429)
        and any(
            k in str(nested.get("message") or payload.get("message") or "").lower()
            for k in ("quota", "rate limit", "capacity", "resource exhausted", "too many requests")
        )
    )
    matched_tokens = sorted(tokens & _STRUCTURED_LIMIT_TOKENS)
    if not (matched_tokens or is_rate_limit_event or is_429_quota):
        return None

    parsed = _parse_structured_reset(payload, now)
    reset_at, raw = parsed if parsed is not None else (None, ",".join(matched_tokens) or status or "429")
    sig_token = ",".join(matched_tokens) or status or "429"
    return LimitEvent(
        reset_at=reset_at,
        raw=raw,
        provider=ev_provider or provider,
        source="structured_event",
        signature=f"structured:{ev_provider or 'unknown'}:{sig_token}:{raw.lower()}",
        line_index=line_index,
    )


def _classify_lines(lines: list[str]) -> list[tuple[int, str, bool]]:
    """Return ``(index, cleaned_text, skippable)`` marking code blocks, quotes, comments, and prose framing."""
    result: list[tuple[int, str, bool]] = []
    fence_marker: str | None = None
    in_multiline_quote = False

    for idx, raw_line in enumerate(lines):
        fence = _FENCE_RE.match(raw_line)
        if fence:
            marker = fence.group(1)[0]
            if fence_marker is None:
                fence_marker = marker
            elif fence_marker == marker:
                fence_marker = None
            result.append((idx, "", True))
            continue
        if fence_marker is not None:
            result.append((idx, "", True))
            continue

        stripped_ws = raw_line.strip()
        if not stripped_ws:
            in_multiline_quote = False
            result.append((idx, "", False))
            continue

        if stripped_ws.startswith(">"):
            result.append((idx, "", True))
            continue

        if in_multiline_quote:
            if stripped_ws.endswith('"') and not stripped_ws.endswith('\\"'):
                in_multiline_quote = False
            result.append((idx, "", True))
            continue

        if stripped_ws.startswith('"') and stripped_ws.count('"') == 1:
            in_multiline_quote = True
            result.append((idx, "", True))
            continue

        cleaned = _strip_box_prefix(raw_line)
        if not cleaned:
            result.append((idx, "", False))
            continue
        if (
            _COMMENT_RE.match(cleaned)
            or _QUOTED_LINE_RE.match(cleaned)
            or _PROSE_FRAME_RE.match(cleaned)
        ):
            result.append((idx, "", True))
            continue
        result.append((idx, cleaned, False))
    return result


def _is_stale(lines: list[tuple[int, str, bool]], end_idx: int) -> bool:
    """Return True when substantial normal output follows ``end_idx``."""
    normal_lines = 0
    normal_chars = 0
    for _idx, text, skipped in lines[end_idx + 1 :]:
        if skipped or not text:
            continue
        if _CHROME_FOOTER_RE.match(text):
            continue
        normal_lines += 1
        normal_chars += len(text)
        if normal_lines >= 3 or normal_chars >= 120:
            return True
    return False


def _collect_banner_block(lines: list[tuple[int, str, bool]], start_idx: int) -> tuple[str, int]:
    """Join a banner header line with up to 3 contiguous non-skippable continuation lines."""
    parts = [lines[start_idx][1]]
    end_idx = start_idx
    for j in range(start_idx + 1, min(len(lines), start_idx + 4)):
        _idx, text, skipped = lines[j]
        if skipped or not text:
            break
        if _CHROME_FOOTER_RE.match(text):
            continue
        # Stop before another independent banner header or JSON event.
        if text.startswith("{") or _match_banner_header(text, provider=None) is not None:
            break
        parts.append(text)
        end_idx = j
    return " ".join(parts), end_idx


def _match_banner_header(text: str, provider: str | None) -> tuple[str, str | None] | None:
    """Return ``(source, matched_provider)`` if ``text`` starts with a quota banner header."""
    body = _BANNER_PREFIX_RE.sub("", text, count=1).strip()
    if not body:
        return None
    for name, pattern in _PROVIDER_PATTERNS:
        if provider is not None and name != provider.lower():
            continue
        if pattern.match(body):
            return "provider_banner", name
    if _GENERIC_BANNER_RE.match(body):
        return "generic_banner", provider
    return None


def _detect_events(
    text: str,
    *,
    now: dt.datetime | None = None,
    provider: str | None = None,
    streaming: bool = False,
) -> list[LimitEvent]:
    """Return all non-stale structured, provider-specific, and generic limit events."""
    now = now or dt.datetime.now().astimezone()
    raw_lines = text.splitlines()
    ends_with_newline = text.endswith("\n")
    classified = _classify_lines(raw_lines)
    events: list[LimitEvent] = []

    for idx, (_line_idx, content, skipped) in enumerate(classified):
        if skipped or not content:
            continue

        structured = _detect_structured_event(content, idx, now, provider)
        if structured is not None:
            if not _is_stale(classified, idx):
                events.append(structured)
            continue

        if provider in (None, "claude") and _CLAUDE_NATIVE_OWNED_RE.match(content):
            if not _is_stale(classified, idx):
                events.append(
                    LimitEvent(
                        reset_at=None,
                        raw=content,
                        provider="claude",
                        source="provider_banner",
                        signature=f"claude:native:{content.lower()}",
                        line_index=idx,
                        native_owned=True,
                    )
                )
            continue

        header = _match_banner_header(content, provider)
        if header is None:
            continue
        source, matched_provider = header

        # Check current line first so a later line's prose doesn't alter it;
        # otherwise check a tight multiline continuation block.
        defer_line = streaming and not ends_with_newline and idx == len(classified) - 1
        reset_info = _extract_reset_from_text(content, now, defer_incomplete_eol=defer_line)
        end_idx = idx
        block_text = content
        if reset_info is None:
            block_text, end_idx = _collect_banner_block(classified, idx)
            if block_text != content:
                defer_block = streaming and not ends_with_newline and end_idx == len(classified) - 1
                reset_info = _extract_reset_from_text(block_text, now, defer_incomplete_eol=defer_block)

        if _is_stale(classified, end_idx):
            continue

        if reset_info is None:
            # Muse banners explicitly omit timestamps; preserve them for callers using feed_event().
            is_muse_stop = (
                matched_provider == "muse"
                or content.lower().startswith("agent loop failed:")
                or "this turn stopped because your usage limit" in block_text.lower()
            )
            if is_muse_stop and source == "provider_banner" and provider in (None, "muse"):
                norm_content = re.sub(r"\s+", " ", content.lower()).strip()
                events.append(
                    LimitEvent(
                        reset_at=None,
                        raw=content,
                        provider="muse",
                        source="provider_banner",
                        signature=f"muse:{norm_content}",
                        line_index=idx,
                    )
                )
            continue

        reset_at, raw = reset_info
        norm_header = re.sub(r"\s+", " ", content.lower()).strip()
        events.append(
            LimitEvent(
                reset_at=reset_at,
                raw=raw,
                provider=matched_provider,
                source=source,
                signature=f"{source}:{matched_provider or 'generic'}:{norm_header}:{raw.lower()}",
                line_index=idx,
            )
        )

    return events


def detect_limit_event(
    text: str,
    *,
    now: dt.datetime | None = None,
    provider: str | None = None,
    require_reset: bool = False,
    streaming: bool = False,
) -> LimitEvent | None:
    """Select the highest-priority active limit event, preferring the latest reset timestamp."""
    events = _detect_events(text, now=now, provider=provider, streaming=streaming)
    if require_reset:
        events = [ev for ev in events if ev.reset_at is not None]
    if not events:
        return None

    # Native-owned cancellation/recovery overrides older banners at the same or earlier position.
    native_events = [ev for ev in events if ev.native_owned]
    if native_events:
        latest_native = max(native_events, key=lambda ev: ev.line_index)
        later_limit = [ev for ev in events if not ev.native_owned and ev.line_index > latest_native.line_index]
        if not later_limit:
            return latest_native
        events = later_limit

    best_priority = max(_SOURCE_PRIORITY[ev.source] for ev in events)
    top_events = [ev for ev in events if _SOURCE_PRIORITY[ev.source] == best_priority]
    return max(
        top_events,
        key=lambda ev: (ev.reset_at if ev.reset_at is not None else -1, ev.line_index),
    )


class LimitWatcher:
    """Streaming terminal watcher that detects active quota/rate-limit signals."""

    def __init__(self, *, provider: str | None = None, max_buffer: int = 20000) -> None:
        self._provider = provider
        self._stream = TerminalBuffer(max_chars=max_buffer)
        self._buf = ""
        self.last_event: LimitEvent | None = None
        self.native_owned = False
        self._last_emitted_sig: str | None = None
        self._last_emitted_reset: int | None = None

    def _resolve_feed(
        self,
        chunk: str,
        *,
        now: dt.datetime | None = None,
        require_reset: bool = False,
    ) -> LimitEvent | None:
        self._buf = self._stream.feed(chunk)
        event = detect_limit_event(self._buf, now=now, provider=self._provider, streaming=True)
        if event is None:
            self._last_emitted_sig = None
            self._last_emitted_reset = None
            self.native_owned = False
            return None

        if event.native_owned:
            self.native_owned = True
            self.last_event = event
            self._last_emitted_reset = None
            if event.signature == self._last_emitted_sig:
                return None
            self._last_emitted_sig = event.signature
            return event

        if require_reset and event.reset_at is None:
            event = detect_limit_event(
                self._buf,
                now=now,
                provider=self._provider,
                require_reset=True,
                streaming=True,
            )
            if event is None or event.reset_at is None:
                return None

        self.native_owned = False
        if event.signature == self._last_emitted_sig:
            return None
        if (
            self._last_emitted_reset is not None
            and event.reset_at is not None
            and event.reset_at <= self._last_emitted_reset
        ):
            return None

        self._last_emitted_sig = event.signature
        self._last_emitted_reset = event.reset_at
        self.last_event = event
        return event

    def feed_event(self, chunk: str, *, now: dt.datetime | None = None) -> LimitEvent | None:
        """Feed a chunk and return a newly active :class:`LimitEvent` (deduplicated)."""
        return self._resolve_feed(chunk, now=now, require_reset=False)

    def feed(self, chunk: str, *, now: dt.datetime | None = None) -> tuple[int, str] | None:
        """Return ``(unix_reset_at, raw_match)`` when a new limit message with a reset time is detected."""
        event = self._resolve_feed(chunk, now=now, require_reset=True)
        if event is None or event.native_owned or event.reset_at is None:
            return None
        return event.reset_at, event.raw

    def reset(self) -> None:
        self._stream.reset()
        self._buf = ""
        self.last_event = None
        # Do not clear native_owned here: ClaudeLimitWatcher sets native_owned=True
        # immediately before calling super().reset() to discard stale buffered banners.
        self._last_emitted_sig = None
        self._last_emitted_reset = None


def resolve_reset_at(
    parsed_reset_at: int | None,
    quota_resets_at: int | None,
    grace_seconds: int,
) -> tuple[int, str]:
    """Pick the best reset timestamp and return ``(wake_at, source)``."""
    now = int(time.time())
    candidates: list[tuple[int, str]] = []

    if quota_resets_at is not None:
        candidates.append((quota_resets_at, "quota API"))
    if parsed_reset_at is not None:
        candidates.append((parsed_reset_at, "terminal message"))

    if not candidates:
        raise RuntimeError("limit detected but no reset time could be resolved")

    reset_at, source = max(candidates, key=lambda item: item[0])
    wake_at = max(now, reset_at) + grace_seconds
    return wake_at, source
