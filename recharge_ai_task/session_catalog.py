"""Read local Claude Code, Muse Code, and Antigravity CLI chat metadata without starting a model."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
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
_CLAUDE_WRAPPER_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<local-command-stdout>",
    "<local-command-caveat>",
    "<system-reminder>",
    "<task-notification>",
)


def _claude_prompt_text(content):
    if isinstance(content, list):
        text = " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    elif isinstance(content, str):
        text = content
    else:
        return ""
    stripped = text.lstrip()
    if stripped.lower().startswith(_CLAUDE_WRAPPER_PREFIXES):
        return ""
    return _title(text)


def _claude_project_index(project_dir, home):
    index_file = Path(project_dir) / "sessions-index.json"
    try:
        if not index_file.is_file() or index_file.is_symlink() or not index_file.resolve().is_relative_to(Path(home).resolve()):
            return {}
        data = json.loads(index_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return {}
    result = {}
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("sessionId"), str):
            result[entry["sessionId"]] = entry
    return result


def _live_claude_sessions(home):
    sessions_dir = Path(home) / "sessions"
    if not sessions_dir.is_dir():
        return {}
    try:
        import psutil
        owner = psutil.Process().username()
    except Exception:
        return {}
    resolved_home = Path(home).resolve()
    live = {}
    for entry in sessions_dir.glob("*.json"):
        try:
            if entry.is_symlink() or not entry.resolve().is_relative_to(resolved_home):
                continue
            data = json.loads(entry.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(data, dict):
                continue
            pid = data.get("pid")
            sid = data.get("sessionId")
            if type(pid) is not int or not isinstance(sid, str) or not sid:
                continue
            proc = psutil.Process(pid)
            if proc.username() != owner or not proc.name().lower().startswith("claude"):
                continue
            live[sid] = data
        except Exception:
            continue
    return live


def muse_home():
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))).expanduser() / "muse"


def _muse_session_index(home, *, session_id=None):
    index_db = Path(home) / "session-index.db"
    try:
        if not index_db.is_file() or index_db.is_symlink() or not index_db.resolve().is_relative_to(Path(home).resolve()):
            return {}
        with closing(sqlite3.connect(f"file:{quote(str(index_db))}?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
            if "session_id" not in columns:
                return {}
            wanted = [col for col in (
                "session_id", "workspace_root", "title", "effective_long_title",
                "session_name", "logged_session_name", "first_user_prompt",
                "updated_at_us", "msp_updated_at_us", "msp_last_activity_at_us",
                "msp_title", "msp_first_user_prompt", "status", "msp_kind", "msp_parent_session_id",
            ) if col in columns]
            query = f"SELECT {','.join(wanted)} FROM sessions"
            params = ()
            if session_id is not None:
                query += " WHERE session_id=?"
                params = (session_id,)
            return {row["session_id"]: dict(row) for row in db.execute(query, params) if isinstance(row["session_id"], str)}
    except (OSError, sqlite3.Error):
        return {}


def _title(value):
    return " ".join(value.split())[:160] if isinstance(value, str) else ""


def _timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip().replace("Z", "+00:00")
    cleaned = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1)[:6]).ljust(6, "0"), cleaned)
    try:
        result = dt.datetime.fromisoformat(cleaned).timestamp()
        return result if 0 < result < 253402300800 else None
    except (ValueError, TypeError, AttributeError):
        return None


def _file_uri_to_path(uri):
    from .antigravity import file_uri_to_path
    return file_uri_to_path(uri)


def _antigravity_status(value):
    return {
        "CASCADE_RUN_STATUS_RUNNING": "Running",
        "CASCADE_RUN_STATUS_IDLE": "Idle",
        "CASCADE_RUN_STATUS_CANCELLING": "Stopping",
    }.get(value, "Saved")


def _read_antigravity_sessions(home, *, conversation_id=None, desktop=False):
    from .antigravity import (
        is_presence_locked,
        load_antigravity_projects,
        read_annotation,
        read_goal_status,
        select_primary_cwd,
    )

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
            "conversation_id", "title", "preview", "last_modified_time", "last_user_input_time",
            "workspace_uris", "status", "project_id", "source", "parent_conversation_id", "killed",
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
                extra = [col for col in ("title", "project", "archived", "last_modified_time", "last_step_created_at") if col in fts_cols]
                if extra:
                    for row in db.execute(f"SELECT conversation_id,{','.join(extra)} FROM conversations_fts WHERE chunk_index=-1"):
                        fts_meta[row["conversation_id"]] = dict(row)
        except sqlite3.Error:
            pass

    native_projects = load_antigravity_projects()
    root_to_project = {}
    for proj in native_projects.values():
        if proj.id in ("default-cli-project", "outside-of-project"):
            continue
        for root in proj.roots:
            try:
                root_to_project[os.path.realpath(root)] = proj.name
            except OSError:
                root_to_project[root] = proj.name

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
        annotation = read_annotation(home, cid)
        if meta.get("archived") or annotation.get("archived"):
            continue
        db_file = conversations_dir / f"{cid}.db"
        if not db_file.is_file() or db_file.is_symlink() or not db_file.resolve().is_relative_to(resolved_conv_dir):
            continue
        try:
            uris = json.loads(row.get("workspace_uris") or "[]")
        except (ValueError, TypeError):
            uris = []
        paths = [path for uri in (uris if isinstance(uris, list) else []) if (path := _file_uri_to_path(uri))]
        project_id = str(row.get("project_id") or "").strip()
        native_proj = native_projects.get(project_id)
        explicit_proj = native_proj if project_id not in ("", "default-cli-project", "outside-of-project") else None
        cwd = select_primary_cwd(paths, explicit_proj)

        title = (
            _title(annotation.get("title"))
            or _title(row.get("title"))
            or _title(meta.get("title"))
            or _title(row.get("preview"))
            or cid
        )

        # Combine summary, FTS, WAL, and DB timestamps for accurate live/idle Last active.
        candidates = []
        for ts_raw in (row.get("last_modified_time"), row.get("last_user_input_time")):
            ts_val = _timestamp(ts_raw)
            if ts_val is not None:
                candidates.append(ts_val)
        for ns_key in ("last_modified_time", "last_step_created_at"):
            ns_val = meta.get(ns_key)
            if type(ns_val) is int and 0 < ns_val < 253402300800_000_000_000:
                candidates.append(ns_val / 1_000_000_000)
        wal_file = conversations_dir / f"{cid}.db-wal"
        try:
            if wal_file.is_file() and wal_file.stat().st_size > 0:
                candidates.append(wal_file.stat().st_mtime)
        except OSError:
            pass
        try:
            db_mtime = db_file.stat().st_mtime
        except OSError:
            db_mtime = None
        run_status = row.get("status") or ""
        if db_mtime is not None and (
            not candidates
            or run_status == "CASCADE_RUN_STATUS_RUNNING"
            or db_mtime - max(candidates) > 60
        ):
            candidates.append(db_mtime)
        updated = max(candidates) if candidates else None

        fts_project = _title(meta.get("project"))
        if explicit_proj and explicit_proj.name:
            project = explicit_proj.name
        elif fts_project and fts_project not in ("CLI Project", "default-cli-project"):
            project = fts_project
        elif cwd and os.path.realpath(cwd) in root_to_project:
            project = root_to_project[os.path.realpath(cwd)]
        elif cwd:
            project = Path(cwd).name
        elif native_proj and native_proj.name:
            project = native_proj.name
        else:
            project = ""

        locked = is_presence_locked(home, cid)
        if desktop:
            session_status = "Open in Antigravity Desktop" if locked else "Saved Antigravity Desktop chat"
        else:
            session_status = "Open in agy CLI" if locked else "Saved agy CLI conversation"

        targets.append(Target(
            "session",
            cid,
            title,
            instance=str(resolved_home),
            endpoint=str(db_file.resolve()),
            cwd=cwd,
            status=session_status,
            task_status=_antigravity_status(run_status),
            goal_status=read_goal_status(db_file, run_status),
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


def read_session(path, provider, home, *, claude_index=None, muse_index=None):
    path, home = Path(path), Path(home)
    session_id = path.stem if provider == "claude" else path.parent.name
    try:
        uuid.UUID(session_id)
    except ValueError:
        return None
    if provider == "claude" and isinstance(claude_index, dict) and claude_index.get("isSidechain") is True:
        return None
    if provider == "muse" and isinstance(muse_index, dict):
        if muse_index.get("msp_parent_session_id"):
            return None
        if str(muse_index.get("msp_kind") or "").strip().lower() in {"subagent", "side", "side_chat", "sidechat", "child"}:
            return None
        if str(muse_index.get("status") or "").strip().lower() in {"deleted", "archived"}:
            return None
    stat = path.stat()
    cache_key = (provider, str(home), str(path))
    index_sig = None
    if provider == "claude" and isinstance(claude_index, dict):
        index_sig = (
            claude_index.get("customTitle"),
            claude_index.get("summary"),
            claude_index.get("firstPrompt"),
            claude_index.get("projectPath"),
            claude_index.get("modified"),
        )
    elif provider == "muse" and isinstance(muse_index, dict):
        index_sig = (
            muse_index.get("workspace_root"),
            muse_index.get("session_name"),
            muse_index.get("logged_session_name"),
            muse_index.get("effective_long_title"),
            muse_index.get("title"),
            muse_index.get("msp_title"),
            muse_index.get("first_user_prompt"),
            muse_index.get("msp_first_user_prompt"),
            muse_index.get("updated_at_us"),
            muse_index.get("msp_updated_at_us"),
            muse_index.get("msp_last_activity_at_us"),
        )
    signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns, index_sig)
    cached = _cache.get(cache_key)
    if cached and cached[0] == signature:
        return cached[1]
    title = explicit_title = auto_title = prompt = last_prompt = cwd = ""
    updated = None
    status = "Saved local session"
    for record in _records(path):
        if provider == "claude":
            if record.get("sessionId", session_id) != session_id or record.get("isSidechain"):
                continue
            if isinstance(record.get("cwd"), str) and record["cwd"].strip():
                cwd = record["cwd"]
            stamp = _timestamp(record.get("timestamp"))
            if stamp is not None:
                updated = max(updated, stamp) if updated is not None else stamp
            rec_type = record.get("type")
            if rec_type in ("custom-title", "agent-name"):
                explicit_title = _title(record.get("customTitle") or record.get("agentName")) or explicit_title
            elif rec_type in ("ai-title", "summary"):
                auto_title = _title(record.get("aiTitle") or record.get("summary")) or auto_title
            elif rec_type == "last-prompt":
                last_prompt = _claude_prompt_text(record.get("lastPrompt")) or last_prompt
            if rec_type == "user" and not record.get("isMeta") and not prompt:
                prompt = _claude_prompt_text((record.get("message") or {}).get("content"))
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
                auto_title = _title(metadata.get("title") or metadata.get("name")) or auto_title
            if record.get("payload_type") in ("session.renamed", "runtime.session.name", "runtime.session.name_assigned"):
                explicit_title = _title(payload.get("name") or payload.get("title")) or explicit_title
            event = payload.get("event") or {}
            if not prompt:
                prompt = _title(payload.get("prompt") or event.get("prompt"))
    if provider == "claude":
        if isinstance(claude_index, dict):
            if not cwd and isinstance(claude_index.get("projectPath"), str) and claude_index["projectPath"].strip():
                cwd = claude_index["projectPath"]
            explicit_title = explicit_title or _title(claude_index.get("customTitle"))
            auto_title = auto_title or _title(claude_index.get("summary"))
            prompt = prompt or _claude_prompt_text(claude_index.get("firstPrompt"))
            idx_stamp = _timestamp(claude_index.get("modified"))
            if idx_stamp is not None:
                updated = max(updated, idx_stamp) if updated is not None else idx_stamp
        if updated is None:
            updated = stat.st_mtime
        title = explicit_title or auto_title or prompt or last_prompt
    else:
        if isinstance(muse_index, dict):
            if not cwd and isinstance(muse_index.get("workspace_root"), str) and muse_index["workspace_root"].strip():
                cwd = muse_index["workspace_root"]
            explicit_title = explicit_title or _title(muse_index.get("session_name") or muse_index.get("logged_session_name"))
            auto_title = auto_title or _title(muse_index.get("effective_long_title") or muse_index.get("title") or muse_index.get("msp_title"))
            prompt = prompt or _title(muse_index.get("first_user_prompt") or muse_index.get("msp_first_user_prompt"))
            for key in ("msp_last_activity_at_us", "msp_updated_at_us", "updated_at_us"):
                stamp = muse_index.get(key)
                if type(stamp) is int and 0 < stamp < 253402300800000000:
                    updated = max(updated or 0, stamp / 1_000_000)
        if updated is None:
            updated = stat.st_mtime
        title = explicit_title or auto_title or prompt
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
        from .antigravity import antigravity_app_home, antigravity_cli_home
        result = Inventory()
        cli_home = antigravity_cli_home()
        app_home = antigravity_app_home()
        stores = [(cli_home, False)]
        if app_home.resolve() != cli_home.resolve():
            stores.append((app_home, True))
        for store_home, is_desktop in stores:
            try:
                result.targets.extend(_read_antigravity_sessions(store_home, desktop=is_desktop))
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                label = "Antigravity Desktop" if is_desktop else "Antigravity CLI"
                result.warnings.append(f"{label} session metadata unavailable: {exc}")
        return result
    if provider == "claude":
        from .claude import claude_home
        home = claude_home()
        paths = (home / "projects").glob("*/*.jsonl")
        live_claude = _live_claude_sessions(home)
        project_indexes = {}
        muse_indexes = {}
    elif provider == "muse":
        home = muse_home()
        paths = (home / "sessions").glob("*/*/*/*/session.jsonl")
        live_claude = {}
        project_indexes = {}
        muse_indexes = _muse_session_index(home)
    else:
        raise ValueError("Unsupported local session provider")
    result = Inventory()
    for path in paths:
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(home.resolve()):
                continue
            claude_entry = None
            muse_entry = None
            if provider == "claude":
                parent_key = str(path.parent)
                if parent_key not in project_indexes:
                    project_indexes[parent_key] = _claude_project_index(path.parent, home)
                claude_entry = project_indexes[parent_key].get(path.stem)
            else:
                muse_entry = muse_indexes.get(path.parent.name)
            target = read_session(path, provider, home, claude_index=claude_entry, muse_index=muse_entry)
            if target:
                if provider == "claude" and target.id in live_claude:
                    target = replace(target, status="Open in Claude Code")
                result.targets.append(target)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            result.warnings.append(f"{provider.title()} session metadata unavailable: {exc}")
    return result


def validate_session(target):
    path = Path(target.endpoint)
    root = Path(target.instance)
    if target.provider == "antigravity":
        from .antigravity import antigravity_app_home
        expected = root / "conversations"
        if not path.resolve().is_relative_to(expected.resolve()) or path.is_symlink():
            raise ValueError("Session transcript does not belong to its provider profile")
        is_desktop = root.resolve() == antigravity_app_home().resolve()
        matches = _read_antigravity_sessions(root, conversation_id=target.id, desktop=is_desktop)
        fresh = matches[0] if len(matches) == 1 else None
        if fresh is None or fresh.id != target.id:
            raise ValueError("Session identity or project changed; refresh the chat list")
        if target.cwd and fresh.cwd:
            if os.path.realpath(fresh.cwd) != os.path.realpath(target.cwd):
                raise ValueError("Session identity or project changed; refresh the chat list")
        elif bool(target.cwd) != bool(fresh.cwd):
            raise ValueError("Session identity or project changed; refresh the chat list")
        return fresh
    expected = root / ("projects" if target.provider == "claude" else "sessions")
    if not path.resolve().is_relative_to(expected.resolve()) or path.is_symlink():
        raise ValueError("Session transcript does not belong to its provider profile")
    claude_entry = _claude_project_index(path.parent, root).get(path.stem) if target.provider == "claude" else None
    muse_entry = _muse_session_index(root, session_id=path.parent.name).get(path.parent.name) if target.provider == "muse" else None
    fresh = read_session(path, target.provider, root, claude_index=claude_entry, muse_index=muse_entry)
    if fresh is None or fresh.id != target.id or fresh.cwd != target.cwd:
        raise ValueError("Session identity or project changed; refresh the chat list")
    if target.provider == "claude" and fresh.id in _live_claude_sessions(root):
        fresh = replace(fresh, status="Open in Claude Code")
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
        from .antigravity import antigravity_app_home, antigravity_cli_home
        if not target.instance:
            return False
        resolved = Path(target.instance).resolve()
        return resolved in {antigravity_cli_home().resolve(), antigravity_app_home().resolve()}
    else:
        return True
    return bool(target.instance) and Path(target.instance).resolve() == expected.resolve()
