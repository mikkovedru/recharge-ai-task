"""Read local Claude Code, Muse Code, and Antigravity CLI chat metadata without starting a model."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
from dataclasses import replace
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import quote, unquote, urlparse
import uuid

from .catalog_cache import (
    CACHE_MAX_ENTRIES as _CACHE_MAX_ENTRIES,
    INVENTORY_FP_MAX as _INVENTORY_FP_MAX,
    build_index_signature as _build_index_signature,
    cache_get as _cache_get,
    cache_set as _cache_set,
    inventory_fingerprint as _inventory_fingerprint,
    inventory_root as _inventory_root,
    read_transcript_records as _read_transcript_records,
    record_inventory_refresh as _record_inventory_refresh,
)
from .domain.statuses import TaskStatus, status_label
from .targets import Target, Inventory

_cache: OrderedDict = OrderedDict()
_cache_lock = threading.Lock()
_inventory_fingerprints: dict[tuple[str, str], tuple] = {}
_inventory_fp_lock = threading.Lock()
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


_ANTIGRAVITY_STATUS_MAP = {
    "CASCADE_RUN_STATUS_RUNNING": TaskStatus.RUNNING,
    "CASCADE_RUN_STATUS_IDLE": TaskStatus.IDLE,
    "CASCADE_RUN_STATUS_CANCELLING": TaskStatus.STOPPING,
}


def _antigravity_status(value):
    return status_label(_ANTIGRAVITY_STATUS_MAP.get(value, TaskStatus.SAVED))


def _antigravity_running_parents(rows, archived_ids=()):
    """Return parents with an explicitly running, non-archived descendant.

    Antigravity can leave a parent run idle while its subagent conversations
    continue. Only the native RUNNING lifecycle value counts as live work.
    Malformed relations and cycles are ignored.
    """
    by_id = {}
    for row in rows:
        cid = row.get("conversation_id")
        if not isinstance(cid, str) or row.get("killed") or cid in archived_ids:
            continue
        try:
            uuid.UUID(cid)
        except (ValueError, TypeError, AttributeError):
            continue
        by_id[cid] = row

    running_parents = set()
    for cid, row in by_id.items():
        if row.get("status") != "CASCADE_RUN_STATUS_RUNNING":
            continue
        path = []
        seen = {cid}
        parent_id = row.get("parent_conversation_id")
        while isinstance(parent_id, str) and parent_id:
            if parent_id in seen:
                path = []
                break
            seen.add(parent_id)
            if parent_id not in by_id:
                break
            path.append(parent_id)
            parent_id = by_id[parent_id].get("parent_conversation_id")
        running_parents.update(path)
    return running_parents


def _read_antigravity_sessions(home, *, conversation_id=None, desktop=False):
    from .antigravity import (
        is_presence_locked,
        load_antigravity_projects,
        read_annotation,
        read_goal_status,
        read_terminal_status,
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
        rows = [dict(row) for row in db.execute(query)]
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

    archived_ids = {cid for cid, meta in fts_meta.items() if meta.get("archived")}
    from .antigravity import read_annotation
    for row in rows:
        cid = row.get("conversation_id")
        if not isinstance(cid, str):
            continue
        try:
            uuid.UUID(cid)
        except ValueError:
            continue
        if read_annotation(home, cid).get("archived"):
            archived_ids.add(cid)
    running_parents = _antigravity_running_parents(rows, archived_ids)

    targets = []
    resolved_home = home.resolve()
    resolved_conv_dir = conversations_dir.resolve()
    for row in rows:
        cid = row.get("conversation_id")
        if not isinstance(cid, str):
            continue
        if conversation_id is not None and cid != conversation_id:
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
        terminal = read_terminal_status(db_file) if run_status == "CASCADE_RUN_STATUS_IDLE" else None
        if run_status == "CASCADE_RUN_STATUS_IDLE" and cid in running_parents:
            run_status = "CASCADE_RUN_STATUS_RUNNING"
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
            task_status=(terminal if terminal and run_status == "CASCADE_RUN_STATUS_IDLE"
                         else _antigravity_status(run_status)),
            goal_status=read_goal_status(db_file, run_status),
            last_active_at=updated,
            provider="antigravity",
            project_name=project,
        ))
    return targets


def _records(path):
    return _read_transcript_records(path)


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
    index_sig = _build_index_signature(provider, claude_index=claude_index, muse_index=muse_index)
    signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns, index_sig)
    hit, cached = _cache_get(_cache, _cache_lock, cache_key, signature)
    if hit:
        return cached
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
                    status=status, task_status=status_label(TaskStatus.SAVED), goal_status=status_label(TaskStatus.UNAVAILABLE),
                    last_active_at=updated, provider=provider, project_name=Path(cwd).name)
    _cache_set(_cache, _cache_lock, cache_key, signature, result, max_entries=_CACHE_MAX_ENTRIES)
    return result


def _opencode_ms(value):
    from .opencode import _epoch
    return _epoch(value)


def _opencode_user_title(data):
    if not isinstance(data, str):
        return ""
    try:
        payload = json.loads(data)
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    text = payload.get("text")
    if not isinstance(text, str):
        content = payload.get("content")
        text = " ".join(p.get("text", "") for p in content or []
                        if isinstance(p, dict) and p.get("type") == "text") or None
    return _title(text) if text and text.strip() else ""


_OPENCODE_SQL_IN_LIMIT = 500


def _opencode_running_parents(rows, started_sessions):
    """Return parents with an active, started descendant in this OpenCode DB."""
    by_id = {}
    for row in rows:
        sid = row.get("id")
        if not isinstance(sid, str) or not sid or row.get("time_archived") is not None:
            continue
        by_id[sid] = row

    running_parents = set()
    for sid in started_sessions:
        row = by_id.get(sid)
        if row is None or row.get("time_idle") is not None:
            continue
        path = []
        seen = {sid}
        parent_id = row.get("parent_id")
        while isinstance(parent_id, str) and parent_id:
            if parent_id in seen:
                path = []
                break
            seen.add(parent_id)
            parent = by_id.get(parent_id)
            if parent is None:
                break
            path.append(parent_id)
            parent_id = parent.get("parent_id")
        running_parents.update(path)
    return running_parents


def _read_opencode_sessions(home, *, session_id=None):
    """Read top-level OpenCode sessions from opencode.db (V2 session_v2, V1 session).

    Titles come from the session row, then the first user message, then the
    slug. Project names come from the project row, then its worktree
    basename, then the session directory basename. Child/subagent sessions
    (parent_id set) and archived sessions are skipped, matching Claude/Muse.
    """
    from .opencode import _connect, opencode_data_home
    home = Path(home or opencode_data_home())
    targets = []
    db, db_path = _connect(home)
    if db is None:
        return _read_opencode_json_sessions(home, session_id=session_id)
    try:
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('session_v2','session','project','session_message')")}
        table = "session_v2" if "session_v2" in tables else ("session" if "session" in tables else None)
        if table is None:
            return _read_opencode_json_sessions(home, session_id=session_id)
        columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        if not {"id", "directory"} <= columns:
            return _read_opencode_json_sessions(home, session_id=session_id)
        wanted = [c for c in (
            "id", "project_id", "parent_id", "slug", "directory", "title",
            "time_created", "time_updated", "time_idle", "idle_outcome", "time_archived",
        ) if c in columns]
        query = f"SELECT {','.join(wanted)} FROM {table}"
        clauses = []
        if "parent_id" in columns:
            clauses.append("(parent_id IS NULL OR parent_id='')")
        if "time_archived" in columns:
            clauses.append("time_archived IS NULL")
        params = ()
        if session_id is not None:
            clauses.append("id=?")
            params = (session_id,)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        order = "time_updated DESC" if "time_updated" in columns else "id"
        query += f" ORDER BY {order}"
        rows = [dict(zip(wanted, row)) for row in db.execute(query, params)]
        if not rows:
            return []

        relation_columns = [c for c in ("id", "parent_id", "time_idle", "time_archived") if c in columns]
        relation_rows = [dict(zip(relation_columns, row)) for row in
                         db.execute(f"SELECT {','.join(relation_columns)} FROM {table}")]

        projects = {}
        project_ids = {
            row["project_id"] for row in rows
            if isinstance(row.get("project_id"), str) and row["project_id"]
        }
        if "project" in tables and project_ids:
            pcols = {r[1] for r in db.execute("PRAGMA table_info(project)")}
            if {"id", "worktree"} <= pcols:
                pwanted = [c for c in ("id", "worktree", "name") if c in pcols]
                pquery = f"SELECT {','.join(pwanted)} FROM project"
                pparams = ()
                if len(project_ids) == 1:
                    pquery += " WHERE id=?"
                    pparams = (next(iter(project_ids)),)
                elif len(project_ids) <= _OPENCODE_SQL_IN_LIMIT:
                    placeholders = ",".join("?" * len(project_ids))
                    pquery += f" WHERE id IN ({placeholders})"
                    pparams = tuple(project_ids)
                for row in db.execute(pquery, pparams):
                    record = dict(zip(pwanted, row))
                    if isinstance(record.get("id"), str):
                        projects[record["id"]] = record

        relation_rows = [row for row in relation_rows if row.get("time_archived") is None]
        candidates = []
        need_title = set()
        need_started = set()
        candidate_ids = {row.get("id") for row in rows}
        descendants = set()
        if "parent_id" in columns:
            children = {}
            for relation_row in relation_rows:
                parent_id = relation_row.get("parent_id")
                child_id = relation_row.get("id")
                if isinstance(parent_id, str) and parent_id and isinstance(child_id, str):
                    children.setdefault(parent_id, []).append(child_id)
            for candidate_id in candidate_ids:
                stack = list(children.get(candidate_id, ()))
                seen = {candidate_id}
                while stack:
                    child_id = stack.pop()
                    if child_id in seen:
                        continue
                    seen.add(child_id)
                    descendants.add(child_id)
                    stack.extend(children.get(child_id, ()))
        for row in rows:
            sid = row.get("id")
            if not isinstance(sid, str) or not sid:
                continue
            cwd = row.get("directory") if isinstance(row.get("directory"), str) else ""
            project = projects.get(row.get("project_id") or "", {})
            if not cwd and isinstance(project.get("worktree"), str):
                cwd = project["worktree"]
            if not cwd:
                continue  # Do not guess project paths.
            idle_at = _opencode_ms(row.get("time_idle")) if "time_idle" in row else None
            candidates.append((row, sid, cwd, project, idle_at))
            if not isinstance(row.get("title"), str):
                need_title.add(sid)
            if idle_at is None and "time_idle" in columns:
                need_started.add(sid)
        for row in relation_rows:
            sid = row.get("id")
            if sid in descendants and row.get("time_idle") is None and "time_idle" in columns:
                need_started.add(sid)

        first_user = {}
        started_sessions = set()
        if "session_message" in tables and (need_title or need_started):
            try:
                if need_started and not need_title:
                    if len(need_started) == 1:
                        only_sid = next(iter(need_started))
                        if db.execute(
                            "SELECT 1 FROM session_message WHERE session_id=? AND type='user' LIMIT 1",
                            (only_sid,),
                        ).fetchone() is not None:
                            started_sessions.add(only_sid)
                    else:
                        if len(need_started) <= _OPENCODE_SQL_IN_LIMIT:
                            placeholders = ",".join("?" * len(need_started))
                            msg_sql = (
                                "SELECT DISTINCT session_id FROM session_message "
                                f"WHERE type='user' AND session_id IN ({placeholders})"
                            )
                            msg_params = tuple(need_started)
                        else:
                            msg_sql = "SELECT DISTINCT session_id FROM session_message WHERE type='user'"
                            msg_params = ()
                        for (sid,) in db.execute(msg_sql, msg_params):
                            if sid in need_started:
                                started_sessions.add(sid)
                else:
                    remaining_title = set(need_title)
                    remaining_started = set(need_started)
                    needed_ids = remaining_title | remaining_started
                    if len(needed_ids) == 1:
                        msg_sql = (
                            "SELECT session_id,data FROM session_message "
                            "WHERE session_id=? AND type='user' ORDER BY time_created ASC"
                        )
                        msg_params = (next(iter(needed_ids)),)
                    elif len(needed_ids) <= _OPENCODE_SQL_IN_LIMIT:
                        placeholders = ",".join("?" * len(needed_ids))
                        msg_sql = (
                            "SELECT session_id,data FROM session_message "
                            f"WHERE type='user' AND session_id IN ({placeholders}) ORDER BY time_created ASC"
                        )
                        msg_params = tuple(needed_ids)
                    else:
                        msg_sql = "SELECT session_id,data FROM session_message WHERE type='user' ORDER BY time_created ASC"
                        msg_params = ()
                    with closing(db.execute(msg_sql, msg_params)) as cursor:
                        for sid, data in cursor:
                            if sid in remaining_started:
                                started_sessions.add(sid)
                                remaining_started.discard(sid)
                            if sid in remaining_title:
                                title_text = _opencode_user_title(data)
                                if title_text:
                                    first_user[sid] = title_text
                                    remaining_title.discard(sid)
                            if not remaining_title and not remaining_started:
                                break
            except sqlite3.Error:
                pass
    finally:
        db.close()

    running_parents = _opencode_running_parents(relation_rows, started_sessions)
    for row, sid, cwd, project, idle_at in candidates:
        proj_name = _title(project.get("name")) if isinstance(project.get("name"), str) else ""
        if not proj_name and isinstance(project.get("worktree"), str) and project["worktree"].strip("/"):
            proj_name = Path(project["worktree"]).name
        if not proj_name:
            proj_name = Path(cwd).name
        updated = _opencode_ms(row.get("time_updated")) or _opencode_ms(row.get("time_created"))
        title = (_title(row.get("title")) if isinstance(row.get("title"), str) else ""
                 or first_user.get(sid, "")
                 or (row.get("slug") if isinstance(row.get("slug"), str) and row["slug"].strip() else "")
                 or sid)
        outcome = row.get("idle_outcome") if isinstance(row.get("idle_outcome"), str) else ""
        if idle_at is None and "time_idle" in columns and sid in started_sessions:
            task_status = status_label(TaskStatus.RUNNING)
        elif outcome == "failed":
            task_status = status_label(TaskStatus.ERROR)
        elif outcome == "succeeded" or idle_at is not None:
            task_status = status_label(TaskStatus.SAVED)
        else:
            task_status = status_label(TaskStatus.SAVED)
        if task_status == status_label(TaskStatus.SAVED) and sid in running_parents:
            task_status = status_label(TaskStatus.RUNNING)
        targets.append(Target(
            "session", sid, title,
            instance=str(home.resolve()), endpoint=str(db_path.resolve()), cwd=cwd,
            status="Saved OpenCode session", task_status=task_status,
            goal_status=status_label(TaskStatus.UNAVAILABLE), last_active_at=updated,
            provider="opencode", project_name=proj_name,
        ))
    return targets


def _read_opencode_json_sessions(home, *, session_id=None):
    """Legacy OpenCode V1 JSON storage fallback: storage/session/<project>/*.json."""
    home = Path(home)
    root = home / "storage" / "session"
    if not root.is_dir():
        return []
    targets = []
    try:
        resolved_root = root.resolve()
        resolved_home = home.resolve()
    except OSError:
        return []
    for path in sorted(root.glob("*/*.json")):
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(resolved_home) \
                    or not path.resolve().is_relative_to(resolved_root):
                continue
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        sid = data.get("id")
        if not isinstance(sid, str) or not sid or data.get("parentID"):
            continue
        if session_id is not None and sid != session_id:
            continue
        times = data.get("time") if isinstance(data.get("time"), dict) else {}
        if times.get("archived"):
            continue
        cwd = data.get("directory") if isinstance(data.get("directory"), str) else ""
        if not cwd:
            continue
        title = _title(data.get("title")) or sid
        targets.append(Target(
            "session", sid, title,
            instance=str(resolved_home), endpoint=str(path.resolve()), cwd=cwd,
            status="Saved OpenCode session", task_status=status_label(TaskStatus.SAVED),
            goal_status=status_label(TaskStatus.UNAVAILABLE),
            last_active_at=_opencode_ms(times.get("updated")) or _opencode_ms(times.get("created")),
            provider="opencode", project_name=Path(cwd).name,
        ))
    return targets


def _gemini_iso(value):
    return _timestamp(value) if isinstance(value, str) else None


def _read_gemini_sessions(home, *, session_id=None):
    """Read top-level Gemini CLI sessions from ``tmp/<project>/chats``.

    JSONL files start with a metadata record (sessionId, kind, times) and
    follow with message records; legacy ``.json`` files hold one record
    with a ``messages`` list. Subagent transcripts (nested directories and
    ``kind == "subagent"``) are skipped. Slug and legacy hash project
    directories can duplicate the same session; the resolved copy wins.
    """
    from .google_ai import _gemini_tail_records, gemini_home, gemini_project_paths, gemini_text_content
    home = Path(home or gemini_home())
    tmp_dir = home / "tmp"
    if not tmp_dir.is_dir():
        return []
    project_paths = gemini_project_paths(home)
    try:
        resolved_home = home.resolve()
    except OSError:
        return []
    found = {}

    def consider(target):
        current = found.get(target.id)
        if current is None:
            found[target.id] = target
            return
        # Prefer a copy whose project directory resolved, then the newer one.
        def rank(item):
            return (bool(item.cwd), item.last_active_at or 0)
        if rank(target) > rank(current):
            found[target.id] = target

    for project_dir in sorted(tmp_dir.iterdir()):
        if not project_dir.is_dir() or project_dir.is_symlink():
            continue
        chats_dir = project_dir / "chats"
        if not chats_dir.is_dir():
            continue
        cwd = project_paths.get(project_dir.name, "")
        if cwd:
            project_name = Path(cwd).name or cwd
        elif len(project_dir.name) == 64 and all(c in "0123456789abcdef" for c in project_dir.name):
            project_name = "Gemini project " + project_dir.name[:8]
        else:
            project_name = re.sub(r"-\d+$", "", project_dir.name) or project_dir.name
        candidates = sorted(chats_dir.glob("*.jsonl")) + sorted(chats_dir.glob("*.json"))
        for path in candidates:
            try:
                if path.is_symlink() or not path.resolve().is_relative_to(resolved_home):
                    continue
            except OSError:
                continue
            metadata = {}
            messages = []
            first_user = ""
            last_record = None
            try:
                if path.suffix == ".jsonl":
                    with path.open("rb") as stream:
                        first_line = stream.readline(1024 * 1024)
                        try:
                            metadata = json.loads(first_line)
                        except ValueError:
                            continue
                        if not isinstance(metadata, dict):
                            continue
                        # First user prompt lives near the head; stop there.
                        for _ in range(200):
                            line = stream.readline(1024 * 1024)
                            if not line:
                                break
                            try:
                                record = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(record, dict) and isinstance(record.get("$set"), dict):
                                metadata.update(record["$set"])
                            if isinstance(record, dict) and record.get("type") == "user":
                                first_user = _title(gemini_text_content(
                                    record.get("content") or record.get("displayContent")))
                                break
                    tail = _gemini_tail_records(path)
                    for record in tail:
                        if isinstance(record.get("$set"), dict):
                            metadata.update(record["$set"])
                        elif record.get("type") in ("user", "gemini", "info", "error", "warning"):
                            last_record = record
                else:
                    with path.open("rb") as stream:
                        raw = stream.read(4 * 1024 * 1024)
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        continue
                    metadata = data
                    messages = data.get("messages") if isinstance(data.get("messages"), list) else []
                    for record in messages:
                        if isinstance(record, dict) and record.get("type") == "user":
                            first_user = _title(gemini_text_content(
                                record.get("content") or record.get("displayContent")))
                            break
                    last_record = messages[-1] if messages else None
            except (OSError, ValueError):
                continue
            sid = metadata.get("sessionId") or metadata.get("session_id")
            if not isinstance(sid, str) or not sid:
                continue
            try:
                uuid.UUID(sid)
            except ValueError:
                continue
            if metadata.get("kind") == "subagent":
                continue
            if session_id is not None and sid != session_id:
                continue
            stamps = [t for t in (
                _gemini_iso(metadata.get("lastUpdated")),
                _gemini_iso(metadata.get("startTime")),
                _gemini_iso(last_record.get("timestamp")) if isinstance(last_record, dict) else None,
            ) if t is not None]
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = None
            updated = max(stamps) if stamps else mtime
            if isinstance(last_record, dict) and last_record.get("type") == "error":
                task_status = status_label(TaskStatus.ERROR)
            elif mtime is not None and time.time() - mtime < 15:
                task_status = status_label(TaskStatus.RUNNING)
            else:
                task_status = status_label(TaskStatus.SAVED)
            title = (_title(metadata.get("summary")) if isinstance(metadata.get("summary"), str) else ""
                     or first_user or sid)
            consider(Target(
                "session", sid, title,
                instance=str(resolved_home), endpoint=str(path.resolve()), cwd=cwd,
                status="Saved Gemini CLI session", task_status=task_status,
                goal_status=status_label(TaskStatus.UNAVAILABLE), last_active_at=updated,
                provider="gemini", project_name=project_name,
            ))
    return sorted(found.values(), key=lambda t: t.last_active_at or 0, reverse=True)


def record_inventory_refresh(targets, *, scope: str = "all", root: Path | None = None) -> int | None:
    """Bump the ``inventory`` revision when fresh target metadata differs from the last snapshot.

    Uses ``persist_if_exists=True`` so read-only calls and tests without an
    initialized ``recharge.sqlite`` never force database creation.
    """
    return _record_inventory_refresh(
        targets,
        scope=scope,
        root=root,
        fingerprints=_inventory_fingerprints,
        lock=_inventory_fp_lock,
        max_entries=_INVENTORY_FP_MAX,
    )


def discover_sessions(provider):
    result = _discover_sessions_impl(provider)
    if result.targets or not result.warnings:
        record_inventory_refresh(result.targets, scope=provider)
    return result


def _discover_sessions_impl(provider):
    if provider == "opencode":
        from .opencode import opencode_data_home
        result = Inventory()
        try:
            result.targets.extend(_read_opencode_sessions(opencode_data_home()))
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            result.warnings.append(f"OpenCode session metadata unavailable: {exc}")
        return result
    if provider == "gemini":
        from .google_ai import gemini_home
        result = Inventory()
        try:
            result.targets.extend(_read_gemini_sessions(gemini_home()))
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            result.warnings.append(f"Gemini CLI session metadata unavailable: {exc}")
        return result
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
    if target.provider == "gemini":
        if path.is_symlink() or not root or not path.resolve().is_relative_to((root / "tmp").resolve()):
            raise ValueError("Session transcript does not belong to its provider profile")
        if path.parent.name != "chats" or path.suffix not in (".jsonl", ".json"):
            raise ValueError("Session transcript does not belong to its provider profile")
        matches = _read_gemini_sessions(root, session_id=target.id)
        fresh = matches[0] if len(matches) == 1 else None
        if fresh is None or fresh.id != target.id:
            raise ValueError("Session identity or project changed; refresh the chat list")
        if target.cwd and fresh.cwd and os.path.realpath(fresh.cwd) != os.path.realpath(target.cwd):
            raise ValueError("Session identity or project changed; refresh the chat list")
        elif bool(target.cwd) != bool(fresh.cwd):
            raise ValueError("Session identity or project changed; refresh the chat list")
        return fresh
    if target.provider == "opencode":
        resolved_path = path.resolve()
        legacy_root = (root / "storage" / "session").resolve()
        legacy = (resolved_path.is_relative_to(legacy_root)
                  and len(resolved_path.relative_to(legacy_root).parts) == 2
                  and path.suffix == ".json")
        if path.is_symlink() or not root or (resolved_path != (root / "opencode.db").resolve() and not legacy):
            raise ValueError("Session transcript does not belong to its provider profile")
        matches = _read_opencode_sessions(root, session_id=target.id)
        fresh = matches[0] if len(matches) == 1 else None
        if fresh is None or fresh.id != target.id or Path(fresh.endpoint).resolve() != resolved_path:
            raise ValueError("Session identity or project changed; refresh the chat list")
        if target.cwd and fresh.cwd and os.path.realpath(fresh.cwd) != os.path.realpath(target.cwd):
            raise ValueError("Session identity or project changed; refresh the chat list")
        elif bool(target.cwd) != bool(fresh.cwd):
            raise ValueError("Session identity or project changed; refresh the chat list")
        return fresh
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


def quota_profile_matches(target, *, current_profile=None):
    """Automatic Code delivery must use the profile whose quota was observed."""
    if target.provider == "codex":
        from .quota import codex_target_profile, normalize_profile_path
        from .targets import codex_home
        default_profile = normalize_profile_path(codex_home())
        active_profile = (
            normalize_profile_path(current_profile)
            if current_profile is not None and str(current_profile).strip()
            else default_profile
        )
        target_profile = normalize_profile_path(codex_target_profile(target))
        if target_profile:
            return target_profile == active_profile
        if target.new_chat is not None:
            return False
        return active_profile == default_profile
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
    elif target.provider == "opencode":
        from .opencode import opencode_data_home
        expected = opencode_data_home()
    elif target.provider == "gemini":
        from .google_ai import gemini_home
        expected = gemini_home()
    else:
        return True
    return bool(target.instance) and Path(target.instance).resolve() == expected.resolve()
