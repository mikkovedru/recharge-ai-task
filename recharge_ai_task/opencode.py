"""OpenCode integration: local session discovery, headless delivery and wrapped terminals.

OpenCode has no single shared account quota. The model provider configured
inside OpenCode (OpenRouter, OpenAI, Anthropic, OpenCode Go, ...) decides
limits, so Recharge never invents quota percentages for it. Dashboard chats
are read directly from the local ``opencode.db`` and continued headlessly
with ``opencode run --session <id>``; automatic dashboard recovery resumes
only chats whose last OpenCode turn ended with a quota/rate-limit error.
Wrapped interactive terminals additionally use explicit "try again in/at"
reset messages shown by the terminal itself.
"""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from urllib.parse import quote

from .parser import LimitWatcher, parse_absolute_time, parse_duration, strip_ansi

NONINTERACTIVE_SUBCOMMANDS = frozenset({
    "acp",
    "api",
    "attach",
    "auth",
    "debug",
    "mcp",
    "models",
    "pair",
    "plugin",
    "reload",
    "run",
    "serve",
    "service",
    "session",
    "stats",
    "uninstall",
    "update",
    "upgrade",
    "web",
})

LIMITATION = (
    "OpenCode chats are discovered from local OpenCode storage and can be "
    "continued headlessly (opencode run --session). OpenCode has no single "
    "shared quota: the model provider configured inside OpenCode decides "
    "limits, so no shared quota percentages are shown. Automatic dashboard "
    "recovery resumes only chats whose last turn ended with a quota or "
    "rate-limit error; wrapped terminals (recharge-ai-task run --provider "
    "opencode) additionally use explicit 'try again in/at' reset messages. "
    "OpenCode's own automatic retries remain in control in terminals."
)


def discover_opencode(explicit=None):
    candidate = explicit or os.environ.get("OPENCODE_CLI_PATH")
    if candidate:
        path = shutil.which(candidate) or str(Path(candidate).expanduser())
        if Path(path).is_file():
            return path
        raise FileNotFoundError(f"OpenCode executable not found: {candidate}")
    path = shutil.which("opencode")
    if path:
        return path
    for directory in (Path.home() / ".opencode/bin", Path.home() / ".local/bin"):
        for name in ("opencode", "opencode.exe"):
            path = directory / name
            if path.is_file():
                return str(path)
    raise FileNotFoundError("Install OpenCode or pass --opencode PATH.")


def fetch_opencode_quota():
    raise RuntimeError(LIMITATION)


def opencode_data_home():
    """Directory holding ``opencode.db`` (``$XDG_DATA_HOME/opencode``)."""
    override = os.environ.get("OPENCODE_DATA_HOME")
    if override:
        return Path(override).expanduser()
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))).expanduser() / "opencode"


def opencode_db_path(home=None):
    return Path(home).expanduser() / "opencode.db" if home else opencode_data_home() / "opencode.db"


def _epoch(value):
    """OpenCode timestamps are milliseconds; tolerate seconds too."""
    if type(value) is int and value > 0:
        if value >= 10**12:  # milliseconds
            seconds = value / 1000
        elif value >= 10**9:  # seconds
            seconds = float(value)
        else:
            return None
        return seconds if seconds < 253402300800 else None
    return None


def _connect(home):
    db_path = opencode_db_path(home)
    if not db_path.is_file() or db_path.is_symlink():
        return None, None
    try:
        resolved_home = Path(home).resolve() if home else opencode_data_home().resolve()
        if not db_path.resolve().is_relative_to(resolved_home):
            return None, None
    except OSError:
        pass
    db = sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db, db_path


# Error types OpenCode records when a turn stops because of provider limits.
LIMIT_ERROR_MARKERS = (
    "quota", "rate_limit", "rate-limit", "ratelimit", "usage_limit",
    "freeusagelimit", "too_many_requests", "resource_exhausted", "capacity",
)


def session_limit_state(home, session_id):
    """Classify a session's last finished turn from ``session_message``.

    Returns one of ``quota`` (last turn stopped by a provider limit),
    ``error`` (another failure), ``idle``/``running``/``unknown``.
    """
    db, _ = _connect(home)
    if db is None:
        return "unknown"
    try:
        with closing(db):
            tables = {r[1] for r in db.execute(
                "SELECT type,name FROM sqlite_master WHERE type='table' AND name='session_message'")}
            if not tables:
                return "unknown"
            rows = db.execute(
                "SELECT type,data FROM session_message WHERE session_id=? ORDER BY time_created DESC LIMIT 12",
                (session_id,),
            ).fetchall()
    except sqlite3.Error:
        return "unknown"
    for row in rows:
        try:
            data = json.loads(row["data"]) if isinstance(row["data"], str) else {}
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if row["type"] == "idle":
            if data.get("outcome") == "succeeded":
                return "idle"
            error = data.get("error") or {}
            text = " ".join(str(error.get(k) or "") for k in ("type", "message")).lower()
            if any(marker in text for marker in LIMIT_ERROR_MARKERS):
                return "quota"
            return "error" if data.get("outcome") == "failed" else "unknown"
        if row["type"] == "assistant":
            error = data.get("error") or {}
            if data.get("finish") == "error" and error:
                text = " ".join(str(error.get(k) or "") for k in ("type", "message")).lower()
                if any(marker in text for marker in LIMIT_ERROR_MARKERS):
                    return "quota"
    return "unknown"


def user_message_count(home, session_id):
    """Count persisted user turns; -1 when the store is unavailable."""
    db, _ = _connect(home)
    if db is None:
        return -1
    try:
        with closing(db):
            row = db.execute(
                "SELECT COUNT(*) FROM session_message WHERE session_id=? AND type='user'",
                (session_id,),
            ).fetchone()
            return int(row[0]) if row else -1
    except sqlite3.Error:
        return -1


_OPENCODE_LIMIT_RE = re.compile(
    r"(?:you[’']ve hit your usage limit|"
    r"(?:(?:usage|rate|quota|free usage)[ _-]?(?:limit|exceeded|exhausted|reached|has been reached)"
    r"|rate[ _-]?limited|too many requests)).*?"
    r"(?P<when>try again\s+at|resets?\s+at|available again\s+at|"
    r"try again\s+in|try again\s+after|retry after)\s+([^\r\n.]+)",
    re.IGNORECASE | re.DOTALL,
)


class OpenCodeLimitWatcher(LimitWatcher):
    """Use explicit reset messages; never add prompts during native retries."""
    def __init__(self):
        super().__init__()
        self.native_retry = False

    def feed(self, chunk):
        self._buf = (self._buf + strip_ansi(chunk))[-20000:]
        if re.search(r"\bretrying\b|\bretry\s+(?:attempt|#|\d)|\battempt\s*#?\s*\d+", self._buf, re.I):
            self.native_retry = True
            self.reset()
            return None
        now = dt.datetime.now().astimezone()
        matches = list(_OPENCODE_LIMIT_RE.finditer(self._buf))
        for match in reversed(matches):
            when = match.group("when").lower()
            raw = match.group(2).strip().rstrip(" .)")
            absolute = when.endswith(" at")
            try:
                reset = parse_absolute_time(raw, now) if absolute else now + parse_duration(raw)
            except ValueError:
                continue
            self.native_retry = False
            return int(reset.timestamp()), raw
        return None
