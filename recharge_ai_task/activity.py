"""Shared, bounded delivery history with privacy controls, redaction, rotation, and diagnostics."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
from enum import Enum
import hashlib
import logging
import os
from pathlib import Path
import platform
import re
import sqlite3
import stat
import time

from . import __version__
from .config import AppConfig, LOG_PRIVACY_LEVELS, PROVIDERS, config_dir, normalize_log_privacy_level
from .fs_security import ensure_private_file, ensure_private_sqlite
from .storage.database import is_unified_db_initialized, open_recharge_db, recharge_db_path
from .storage.revisions import bump_revision

_log = logging.getLogger("recharge-ai-task.activity")

STANDARD_MESSAGE_MAX_CHARS = 2000
FULL_MESSAGE_MAX_CHARS = 16000
DETAIL_MAX_CHARS = 4000
_TRUNCATED_SUFFIX = "... [truncated]"


class LogPrivacyLevel(str, Enum):
    """Controls how much prompt text is retained in local activity logs."""

    MINIMAL = "minimal"
    STANDARD = "standard"
    FULL = "full"


# Ordered from broadest multi-line blocks and auth headers to provider token formats
# and generic key/value assignments.
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*(?:bearer|basic|token)\s+)([A-Za-z0-9._~+/=-]{8,})"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]{16,})")
_PROVIDER_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-(?:ant|proj)-[A-Za-z0-9_-]{12,}\b"), "[REDACTED:api_key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED:api_key]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{32,}\b"), "[REDACTED:api_key]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED:token]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"), "[REDACTED:token]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:aws_key]"),
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:[a-z0-9_]*_)?(?:api[_-]?key|access[_-]?token|auth[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|password|passwd|secret(?:[_-]?key)?|token)"
    r'["\']?\s*[:=]\s*)'
    r'(?:"([^"\r\n]{4,})"|\'([^\'\r\n]{4,})\'|([^\s,;\'"}\]]{4,}))'
)
_SKIP_SECRET_VALUES = frozenset({"none", "null", "true", "false"})


def _redact_kv_match(match: re.Match[str]) -> str:
    prefix = match.group(1)
    double_q, single_q, bare = match.group(2), match.group(3), match.group(4)
    value = double_q if double_q is not None else single_q if single_q is not None else bare or ""
    stripped = value.strip()
    if (
        stripped.lower() in _SKIP_SECRET_VALUES
        or stripped.startswith("[REDACTED")
        or stripped.startswith("$")
        or stripped.startswith("os.environ")
        or stripped.startswith("<")
    ):
        return match.group(0)
    if double_q is not None:
        return f'{prefix}"[REDACTED:secret]"'
    if single_q is not None:
        return f"{prefix}'[REDACTED:secret]'"
    return f"{prefix}[REDACTED:secret]"


def redact_secrets(text: str) -> str:
    """Redact common API keys, tokens, credentials, and private key blocks from ``text``."""
    if not text:
        return text
    result = _PEM_PRIVATE_KEY_RE.sub("[REDACTED:private_key]", text)
    result = _URL_CREDENTIALS_RE.sub(r"\1[REDACTED:credentials]@", result)
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED:token]", result)
    result = _BEARER_TOKEN_RE.sub(r"\1[REDACTED:token]", result)
    for pattern, replacement in _PROVIDER_SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    result = _KV_SECRET_RE.sub(_redact_kv_match, result)
    return result


class RedactingLogFilter(logging.Filter):
    """Logging filter that scrubs credentials from formatted log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        scrubbed = redact_secrets(rendered)
        if scrubbed != rendered:
            record.msg = scrubbed
            record.args = ()
        return True


def _resolve_privacy_level(privacy_level: LogPrivacyLevel | str | None) -> LogPrivacyLevel:
    if isinstance(privacy_level, LogPrivacyLevel):
        return privacy_level
    if privacy_level is not None:
        return LogPrivacyLevel(normalize_log_privacy_level(privacy_level, strict=True))
    try:
        return LogPrivacyLevel(normalize_log_privacy_level(AppConfig.load().log_privacy_level))
    except Exception:
        return LogPrivacyLevel.STANDARD


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    keep = max(0, max_chars - len(_TRUNCATED_SUFFIX))
    return text[:keep] + _TRUNCATED_SUFFIX


def sanitize_message(
    message: str,
    privacy_level: LogPrivacyLevel | str | None = LogPrivacyLevel.STANDARD,
) -> str:
    """Sanitize a prompt/message string according to ``privacy_level``."""
    if not message:
        return ""
    level = _resolve_privacy_level(privacy_level)
    if level is LogPrivacyLevel.MINIMAL:
        digest = hashlib.sha256(message.encode("utf-8", errors="replace")).hexdigest()[:8]
        return f"[redacted: {len(message)} chars, sha256:{digest}]"
    redacted = redact_secrets(message)
    limit = FULL_MESSAGE_MAX_CHARS if level is LogPrivacyLevel.FULL else STANDARD_MESSAGE_MAX_CHARS
    return _truncate(redacted, limit)


def sanitize_detail(detail: str) -> str:
    """Redact credentials and bound diagnostic detail text."""
    if not detail:
        return ""
    return _truncate(redact_secrets(detail), DETAIL_MAX_CHARS)


def rotate_log_file(path: Path, *, max_bytes: int = 2_000_000, backups: int = 3) -> bool:
    """Rotate ``path`` when its size reaches ``max_bytes``, keeping files user-private (``0600``).

    Returns ``True`` if rotation occurred, ``False`` otherwise. Symlinks and non-regular
    files are ignored without following them.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    if backups < 0:
        raise ValueError("backups must be non-negative")
    target = Path(path)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    ensure_private_file(target)
    if st.st_size < max_bytes:
        return False

    if backups == 0:
        target.unlink(missing_ok=True)
        return True

    oldest = target.with_name(f"{target.name}.{backups}")
    if oldest.exists() or oldest.is_symlink():
        oldest.unlink(missing_ok=True)

    for index in range(backups - 1, 0, -1):
        src = target.with_name(f"{target.name}.{index}")
        dst = target.with_name(f"{target.name}.{index + 1}")
        try:
            src_st = os.lstat(src)
        except OSError:
            continue
        if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISREG(src_st.st_mode):
            continue
        os.replace(src, dst)
        ensure_private_file(dst)

    first_backup = target.with_name(f"{target.name}.1")
    os.replace(target, first_backup)
    ensure_private_file(first_backup)
    return True


class ActivityLog:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else recharge_db_path()
        self._unified = path is None or self.path.name == "recharge.sqlite"
        if self._unified:
            if is_unified_db_initialized(self.path):
                return
            with closing(open_recharge_db(self.path, timeout=2)):
                pass
            return
        ensure_private_sqlite(self.path)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL,
                title TEXT NOT NULL, source TEXT NOT NULL, action TEXT NOT NULL,
                status TEXT NOT NULL, detail TEXT NOT NULL, message TEXT NOT NULL,
                project_name TEXT NOT NULL DEFAULT '')""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(activity)")}
            if "provider" not in columns:
                try:
                    db.execute("ALTER TABLE activity ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    if "provider" not in {row[1] for row in db.execute("PRAGMA table_info(activity)")}:
                        raise
            if "project_name" not in columns:
                try:
                    db.execute("ALTER TABLE activity ADD COLUMN project_name TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    if "project_name" not in {row[1] for row in db.execute("PRAGMA table_info(activity)")}:
                        raise
        ensure_private_sqlite(self.path)

    def _connect(self) -> sqlite3.Connection:
        if self._unified:
            return open_recharge_db(self.path, timeout=2)
        conn = sqlite3.connect(self.path, timeout=2)
        conn.row_factory = sqlite3.Row
        return conn

    def record(self, target, source, action, status, detail="", message="", *, privacy_level=None, max_rows=None):
        level = _resolve_privacy_level(privacy_level)
        if max_rows is None:
            try:
                resolved_max_rows = AppConfig.load().effective_retention_policy().activity_max_rows
            except Exception:
                resolved_max_rows = 10_000
        else:
            resolved_max_rows = max(1, int(max_rows))
        safe_title = redact_secrets(target.title or "")
        safe_project = redact_secrets(target.project_name or "")
        safe_detail = sanitize_detail(detail)
        safe_message = sanitize_message(message, level)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO activity(created,title,source,action,status,detail,message,project_name,provider) VALUES (?,?,?,?,?,?,?,?,?)",
                (time.time(), safe_title, source, action, status, safe_detail, safe_message, safe_project, target.provider),
            )
            db.execute("DELETE FROM activity WHERE id <= (SELECT MAX(id)-? FROM activity)", (resolved_max_rows,))
            if self._unified:
                bump_revision("activity", conn=db)

    def read(self, after=0, limit=200):
        with closing(self._connect()) as db:
            if not after:
                rows = db.execute("SELECT * FROM (SELECT * FROM activity ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,))
            else:
                rows = db.execute("SELECT * FROM activity WHERE id>? ORDER BY id LIMIT ?", (after, limit))
            return [dict(row) for row in rows]

    def query(
        self,
        *,
        provider: str = "",
        project_name: str = "",
        session: str = "",
        action: str = "",
        status: str = "",
        limit: int = 500,
    ) -> list[dict]:
        """Return newest-first activity rows matching optional parameterized filters."""
        clauses: list[str] = []
        params: list[object] = []
        if provider and provider.strip().lower() != "all":
            clauses.append("LOWER(provider) = ?")
            params.append(provider.strip().lower())
        if project_name and project_name.strip().lower() != "all":
            clauses.append("project_name = ?")
            params.append(project_name)
        if session and session.strip():
            escaped = session.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("LOWER(title) LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        if action and action.strip().lower() != "all":
            clauses.append("LOWER(action) = ?")
            params.append(action.strip().lower())
        if status and status.strip().lower() != "all":
            clauses.append("LOWER(status) = ?")
            params.append(status.strip().lower())
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        safe_limit = max(1, min(5000, int(limit)))
        params.append(safe_limit)
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT * FROM activity{where} ORDER BY id DESC LIMIT ?",
                params,
            )
            return [dict(row) for row in rows]


def record(target, source, action, status, detail="", message="", *, privacy_level=None):
    # Logging trouble must not replace the actual delivery result.
    try:
        ActivityLog().record(target, source, action, status, detail, message, privacy_level=privacy_level)
    except Exception:
        _log.exception("Could not record delivery activity")


def _load_config_dict(root: Path) -> dict:
    path = root / "config.json"
    if not path.is_file():
        return {}
    ensure_private_file(path)
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_activity_rows(root: Path, limit: int) -> list[dict]:
    if limit <= 0:
        return []
    candidates = (root / "recharge.sqlite", root / "delivery.sqlite")
    db_path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if db_path is None:
        return []
    ensure_private_sqlite(db_path)
    try:
        with closing(sqlite3.connect(db_path, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='activity'"
            ).fetchone()
            if not exists:
                return []
            rows = db.execute(
                "SELECT * FROM (SELECT * FROM activity ORDER BY id DESC LIMIT ?) ORDER BY id",
                (limit,),
            )
            return [dict(row) for row in rows]
    except sqlite3.Error:
        return []


def export_sanitized_diagnostics(
    config_root: Path | None = None,
    *,
    limit: int = 200,
) -> dict:
    """Build a JSON-serializable diagnostic bundle with secrets and prompts sanitized."""
    root = Path(config_root) if config_root is not None else config_dir()
    bounded_limit = max(0, min(1000, int(limit)))
    raw_cfg = _load_config_dict(root)
    privacy_level = LogPrivacyLevel(normalize_log_privacy_level(raw_cfg.get("log_privacy_level")))

    desktop_targets = raw_cfg.get("desktop_targets")
    targets_list = desktop_targets if isinstance(desktop_targets, list) else []
    provider_counts: dict[str, int] = {}
    for item in targets_list:
        if not isinstance(item, dict):
            continue
        prov = str(item.get("provider") or "unknown")
        provider_counts[prov] = provider_counts.get(prov, 0) + 1

    configured_providers = [
        prov
        for prov in PROVIDERS
        if raw_cfg.get(f"{prov}_path") or raw_cfg.get(f"{prov}_args")
    ]
    raw_prompt = raw_cfg.get("continue_prompt")
    prompt_preview = (
        sanitize_message(
            str(raw_prompt),
            LogPrivacyLevel.MINIMAL if privacy_level is LogPrivacyLevel.MINIMAL else LogPrivacyLevel.STANDARD,
        )
        if isinstance(raw_prompt, str)
        else ""
    )

    recipient_keys = raw_cfg.get("recipient_keys")
    config_summary = {
        "mode": raw_cfg.get("mode", "cli"),
        "provider": raw_cfg.get("provider") if raw_cfg.get("provider") in PROVIDERS else "codex",
        "goal_mode": bool(raw_cfg.get("goal_mode", True)),
        "grace_seconds": int(raw_cfg.get("grace_seconds", 60)) if isinstance(raw_cfg.get("grace_seconds", 60), (int, float)) else 60,
        "poll_seconds": int(raw_cfg.get("poll_seconds", 30)) if isinstance(raw_cfg.get("poll_seconds", 30), (int, float)) else 30,
        "monitoring_enabled": bool(raw_cfg.get("monitoring_enabled", False)),
        "autostart": bool(raw_cfg.get("autostart", False)),
        "color_theme": raw_cfg.get("color_theme") if raw_cfg.get("color_theme") in ("dark", "light", "auto") else "auto",
        "log_privacy_level": privacy_level.value,
        "available_privacy_levels": list(LOG_PRIVACY_LEVELS),
        "prompt_limit": raw_cfg.get("prompt_limit"),
        "goal_limit": raw_cfg.get("goal_limit"),
        "continue_prompt": prompt_preview,
        "configured_providers": configured_providers,
        "desktop_target_count": len(targets_list),
        "recipient_count": len(recipient_keys) if isinstance(recipient_keys, list) else 0,
    }

    activity_entries = []
    for row in _read_activity_rows(root, bounded_limit):
        # Re-sanitize on export so tightening privacy_level also hides older stored prompts.
        export_level = privacy_level
        activity_entries.append({
            "id": row.get("id"),
            "created": row.get("created"),
            "provider": str(row.get("provider") or ""),
            "source": str(row.get("source") or ""),
            "action": str(row.get("action") or ""),
            "status": str(row.get("status") or ""),
            "title": redact_secrets(str(row.get("title") or "")),
            "project_name": redact_secrets(str(row.get("project_name") or "")),
            "detail": sanitize_detail(str(row.get("detail") or "")),
            "message": sanitize_message(str(row.get("message") or ""), export_level),
        })

    return {
        "schema_version": 1,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "app_version": __version__,
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "privacy_level": privacy_level.value,
        "config": config_summary,
        "providers": {
            "configured": configured_providers,
            "target_counts": provider_counts,
        },
        "activity": activity_entries,
    }


def target_label(target):
    provider = {"claude": "Claude · ", "muse": "Muse Code · ", "antigravity": "Antigravity · ",
                "gemini": "Gemini · ", "opencode": "OpenCode · "}.get(target.provider, "")
    return f"{provider}{target.title} [Project: {target.project_name or 'not available'}]"


def display_event(event):
    action = {
        "prompt": "Message",
        "goal": "Goal",
        "signals": "Signals",
        "followup_prompt": "Queued message",
        "followup_goal": "Queued goal",
        "native_queue": "Native queue",
        "ping": "Ping",
        "ping_reply": "Ping reply",
        "ping_reset": "Quota reset",
    }.get(event["action"], event["action"])
    status = event["status"]
    project = event.get("project_name") or "not available"
    provider = {"codex": "Codex", "claude": "Claude", "muse": "Muse", "gemini": "Gemini", "antigravity": "Antigravity", "opencode": "OpenCode"}.get(event.get("provider"), "Provider unknown")
    text = f"[{provider}] {event['source'].title()} · {event['title']} [Project: {project}] · {action}: {status}"
    if event["detail"]:
        text += " — " + event["detail"]
    if event["message"]:
        text += ("\nReply text: " if event["action"] == "ping_reply" else "\nMessage text: ") + event["message"]
    level = "error" if status in {"failed", "uncertain"} else "warning" if status == "skipped" else "success" if status in {"accepted", "verified"} else "normal"
    if event["action"] in {"ping", "ping_reply"}:
        level = "error" if status in {"error", "failed"} else "success" if status in {"ok", "accepted", "verified"} else level
    return text, level
