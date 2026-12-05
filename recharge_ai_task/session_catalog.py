"""Read local Claude Code, Muse Code, and Antigravity CLI chat metadata without starting a model."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote, unquote, urlparse
import uuid

from .targets import Target, Inventory

_cache = {}


def muse_home():
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))).expanduser() / "muse"


def _title(value):
    return " ".join(value.split())[:160] if isinstance(value, str) else ""


def _timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = re.sub(r"(\.\d{6})\d+", r"\1", value.strip())
    try:
        result = dt.datetime.fromisoformat(cleaned.replace("Z", "+00:00")).timestamp()
        return result if 0 < result < 253402300800 else None
    except (ValueError, TypeError, AttributeError):
        return None


def _file_uri_to_path(uri):
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return ""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return ""
    path = unquote(parsed.path)
    if re.match(r"^/[A-Za-z]:/", path):
        path = path[1:]
    return path


def _antigravity_status(value):
    return {
        "CASCADE_RUN_STATUS_RUNNING": "Running",
        "CASCADE_RUN_STATUS_IDLE": "Idle",
        "CASCADE_RUN_STATUS_CANCELLING": "Stopping",
    }.get(value, "Saved")


def _read_antigravity_sessions(home, *, conversation_id=None):
    home = Path(home)
    summary_db = home / "conversation_summaries.db"
    if not summary_db.is_file() or summary_db.is_symlink() or not summary_db.resolve().is_relative_to(home.resolve()):
        return []
    conversations_dir = home / "conversations"
    with closing(sqlite3.connect(f"file:{quote(str(summary_db))}?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        columns = {row[1] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
        if not {"conversation_id", "workspace_uris"} <= columns:
            return []
        wanted = [col for col in (
            "conversation_id", "title", "preview", "last_modified_time",
            "workspace_uris", "status", "parent_conversation_id", "killed",
        ) if col in columns]
        query = f"SELECT {','.join(wanted)} FROM conversation_summaries"
        params = ()
        if conversation_id is not None:
            query += " WHERE conversation_id=?"
            params = (conversation_id,)
        rows = [dict(row) for row in db.execute(query, params)]
        fts_meta = {}
        try:
            fts_cols = {row[1] for row in db.execute("PRAGMA table_info(conversations_fts)")}
            if {"conversation_id", "chunk_index"} <= fts_cols:
                extra = [col for col in ("project", "archived") if col in fts_cols]
                if extra:
                    for row in db.execute(f"SELECT conversation_id,{','.join(extra)} FROM conversations_fts WHERE chunk_index=-1"):
                        fts_meta[row["conversation_id"]] = dict(row)
        except sqlite3.Error:
            pass

    targets = []
    resolved_home = home.resolve()
    resolved_conv_dir = conversations_dir.resolve()
    for row in rows:
        cid = row.get("conversation_id")
        if not isinstance(cid, str):
            continue
        try:
            uuid.UUID(cid)
        except ValueError:
            continue
        if row.get("parent_conversation_id") or row.get("killed"):
            continue
        meta = fts_meta.get(cid, {})
        if meta.get("archived"):
            continue
        db_file = conversations_dir / f"{cid}.db"
        if not db_file.is_file() or db_file.is_symlink() or not db_file.resolve().is_relative_to(resolved_conv_dir):
            continue
        try:
            uris = json.loads(row.get("workspace_uris") or "[]")
        except (ValueError, TypeError):
            uris = []
        cwd = next((path for uri in (uris if isinstance(uris, list) else []) if (path := _file_uri_to_path(uri))), "")
        if not cwd:
            continue
        title = _title(row.get("title")) or _title(row.get("preview")) or cid
        updated = _timestamp(row.get("last_modified_time"))
        if updated is None:
            try:
                updated = db_file.stat().st_mtime
            except OSError:
                updated = None
        project = _title(meta.get("project"))
        if not project or project == "CLI Project":
            project = Path(cwd).name
        targets.append(Target(
            "session",
            cid,
            title,
            instance=str(resolved_home),
            endpoint=str(db_file.resolve()),
            cwd=cwd,
            status="Saved agy CLI conversation",
            task_status=_antigravity_status(row.get("status")),
            goal_status="Unavailable",
            last_active_at=updated,
            provider="antigravity",
            project_name=project,
        ))
    return targets


def _records(path):
    # Session files can contain gigabytes of tool output. Metadata lives near
    # the start; recent names/status live at the end. Never scan entire logs.
    with path.open("rb") as stream:
        head = stream.read(256 * 1024)
        stream.seek(0, 2)
        size = stream.tell()
        if size > len(head):
            stream.seek(max(len(head), size - 256 * 1024))
            tail = stream.read().split(b"\n", 1)[-1]
        else:
            tail = b""
    for line in (head + b"\n" + tail).splitlines():
        try:
            value = json.loads(line)
        except (ValueError, UnicodeError):
            continue  # Includes a partially written last record.
        if isinstance(value, dict):
            yield value


def read_session(path, provider, home):
    path, home = Path(path), Path(home)
    session_id = path.stem if provider == "claude" else path.parent.name
    try:
        uuid.UUID(session_id)
    except ValueError:
        return None
    stat = path.stat()
    cache_key = (provider, str(home), str(path))
    signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    cached = _cache.get(cache_key)
    if cached and cached[0] == signature:
        return cached[1]
    title = prompt = cwd = ""
    updated = None
    status = "Saved local session"
    for record in _records(path):
        if provider == "claude":
            if record.get("sessionId", session_id) != session_id or record.get("isSidechain"):
                continue
            if isinstance(record.get("cwd"), str):
                cwd = record["cwd"]
            updated = _timestamp(record.get("timestamp")) or updated
            if record.get("type") in ("custom-title", "summary"):
                title = _title(record.get("customTitle") or record.get("summary")) or title
            if record.get("type") == "user" and not record.get("isMeta") and not prompt:
                content = (record.get("message") or {}).get("content")
                if isinstance(content, list):
                    content = " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
                prompt = _title(content)
        else:
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            stream = record.get("stream") or {}
            if stream.get("kind") != "session" or stream.get("id") != session_id:
                continue
            stamp = record.get("recorded_at")
            if type(stamp) is int and 0 < stamp < 253402300800000000:
                updated = max(updated or 0, stamp / 1_000_000)
            if record.get("payload_type") == "runtime.session.metadata":
                metadata = payload.get("record") or {}
                cwd = metadata.get("workspace_root") or cwd
                title = _title(metadata.get("title") or metadata.get("name")) or title
            if record.get("payload_type") in ("session.renamed", "runtime.session.name", "runtime.session.name_assigned"):
                title = _title(payload.get("name") or payload.get("title")) or title
            event = payload.get("event") or {}
            if not prompt:
                prompt = _title(payload.get("prompt") or event.get("prompt"))
    if not cwd:
        return None  # Do not guess project paths by decoding directory names.
    result = Target("session", session_id, title or prompt or session_id,
                    instance=str(home.resolve()), endpoint=str(path.resolve()), cwd=cwd,
                    status=status, task_status="Saved", goal_status="Unavailable",
                    last_active_at=updated, provider=provider, project_name=Path(cwd).name)
    if len(_cache) > 10000:
        _cache.clear()
    _cache[cache_key] = (signature, result)
    return result


def discover_sessions(provider):
    if provider == "antigravity":
        from .antigravity import antigravity_cli_home
        result = Inventory()
        try:
            result.targets.extend(_read_antigravity_sessions(antigravity_cli_home()))
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            result.warnings.append(f"Antigravity session metadata unavailable: {exc}")
        return result
    if provider == "claude":
        from .claude import claude_home
        home = claude_home()
        paths = (home / "projects").glob("*/*.jsonl")
    elif provider == "muse":
        home = muse_home()
        paths = (home / "sessions").glob("*/*/*/*/session.jsonl")
    else:
        raise ValueError("Unsupported local session provider")
    result = Inventory()
    for path in paths:
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(home.resolve()):
                continue
            target = read_session(path, provider, home)
            if target:
                result.targets.append(target)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            result.warnings.append(f"{provider.title()} session metadata unavailable: {exc}")
    return result


def validate_session(target):
    path = Path(target.endpoint)
    root = Path(target.instance)
    if target.provider == "antigravity":
        expected = root / "conversations"
        if not path.resolve().is_relative_to(expected.resolve()) or path.is_symlink():
            raise ValueError("Session transcript does not belong to its provider profile")
        matches = _read_antigravity_sessions(root, conversation_id=target.id)
        fresh = matches[0] if len(matches) == 1 else None
        if fresh is None or fresh.id != target.id or fresh.cwd != target.cwd:
            raise ValueError("Session identity or project changed; refresh the chat list")
        return fresh
    expected = root / ("projects" if target.provider == "claude" else "sessions")
    if not path.resolve().is_relative_to(expected.resolve()) or path.is_symlink():
        raise ValueError("Session transcript does not belong to its provider profile")
    fresh = read_session(path, target.provider, root)
    if fresh is None or fresh.id != target.id or fresh.cwd != target.cwd:
        raise ValueError("Session identity or project changed; refresh the chat list")
    return fresh


def quota_profile_matches(target):
    """Automatic Code delivery must use the profile whose quota was observed."""
    if target.new_chat is not None and target.provider == "codex":
        from .targets import codex_home
        return bool(target.instance) and Path(target.instance).resolve() == codex_home().resolve()
    if target.kind != "session" and target.new_chat is None:
        return True
    if target.provider == "claude":
        from .claude import claude_home
        expected = claude_home()
    elif target.provider == "muse":
        expected = muse_home()
    elif target.provider == "antigravity":
        from .antigravity import antigravity_cli_home
        expected = antigravity_cli_home()
    else:
        return True
    return bool(target.instance) and Path(target.instance).resolve() == expected.resolve()
