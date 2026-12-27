"""Google Antigravity (desktop app and agy CLI) discovery and machine-readable quota."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import quote, unquote, urlparse

from .google_ai import discover_google_cli
from .quota import Quota, RateWindow

NONINTERACTIVE_SUBCOMMANDS = frozenset({
    "acp",
    "agent",
    "agents",
    "changelog",
    "conversations",
    "help",
    "install",
    "mcp",
    "mic-serve",
    "models",
    "plugin",
    "plugins",
    "remote-control",
    "update",
    "usage",
})

_goal_status_cache: dict[tuple[str, tuple[int, int, int], tuple[int, int], str], str] = {}
_terminal_status_cache: dict[tuple, str | None] = {}
_QUOTA_ERROR_MARKERS = (
    re.compile(rb"\bresource_exhausted\b", re.I),
    re.compile(rb"\bquota(?:\s+(?:has\s+been|is))?\s+(?:reached|exceeded|exhausted)\b", re.I),
    re.compile(rb"\bquota[_ -]exhausted\b", re.I),
    re.compile(rb"\brate\s+limit(?:\s+(?:has\s+been|is))?\s+(?:reached|exceeded|exhausted)\b", re.I),
    re.compile(rb"\b(?:http|code)\s*[:=]?\s*429\b", re.I),
    re.compile(rb'"code"\s*:\s*429\b', re.I),
)


@dataclass(frozen=True)
class AntigravityProject:
    id: str
    name: str
    roots: tuple[str, ...] = ()


def antigravity_cli_home() -> Path:
    explicit = os.environ.get("ANTIGRAVITY_CLI_HOME")
    return Path(explicit).expanduser() if explicit else Path.home() / ".gemini" / "antigravity-cli"


def antigravity_app_home() -> Path:
    explicit = os.environ.get("ANTIGRAVITY_APP_HOME")
    return Path(explicit).expanduser() if explicit else Path.home() / ".gemini" / "antigravity"


def antigravity_config_home() -> Path:
    explicit = os.environ.get("ANTIGRAVITY_CONFIG_HOME")
    if explicit:
        return Path(explicit).expanduser()
    if os.environ.get("ANTIGRAVITY_CLI_HOME") or os.environ.get("ANTIGRAVITY_APP_HOME"):
        base = antigravity_cli_home() if os.environ.get("ANTIGRAVITY_CLI_HOME") else antigravity_app_home()
        return base.parent / "config"
    return Path.home() / ".gemini" / "config"


def antigravity_desktop_config_dir() -> Path:
    """Locate Antigravity Desktop's Electron user-data folder (contains app_storage.json)."""
    explicit = os.environ.get("ANTIGRAVITY_DESKTOP_CONFIG_DIR")
    if explicit:
        return Path(explicit).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        return base / "Antigravity"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Antigravity"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))).expanduser() / "Antigravity"


def antigravity_send_shortcut(config_dir: Path | None = None) -> str:
    """Read Antigravity Desktop's sendMessageShortcut setting ('modEnter', 'enter', or '')."""
    path = (config_dir or antigravity_desktop_config_dir()) / "app_storage.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    raw = data.get("sendMessageShortcut")
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lower().replace("_", "").replace("-", "").replace(" ", "")
    if cleaned in {"modenter", "ctrlenter", "ctrl+enter", "cmdenter", "cmd+enter",
                   "metaenter", "meta+enter", "cmdorctrl+enter", "control+enter"}:
        return "modEnter"
    if cleaned in {"enter", "return"}:
        return "enter"
    return ""


def antigravity_permission_mode(config_home: Path | None = None) -> str:
    """Map the user's configured Antigravity permissionPreset to its ACP mode ID."""
    path = (config_home or antigravity_config_home()) / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    settings = data.get("userSettings")
    if not isinstance(settings, dict):
        return ""
    preset = settings.get("permissionPreset")
    return {
        "AGENT_PERMISSION_PRESET_AUTO": "auto",
        "AGENT_PERMISSION_PRESET_ACCEPT_EDITS": "accept-edits",
    }.get(preset, "")


def file_uri_to_path(uri: object) -> str:
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return ""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return ""
    path = unquote(parsed.path)
    if re.match(r"^/[A-Za-z]:/", path):
        path = path[1:]
        if os.name == "nt":
            path = os.path.normpath(path)
    return path


def _canonical_path(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def load_antigravity_projects(config_home: Path | None = None) -> dict[str, AntigravityProject]:
    """Read native Antigravity projects from ~/.gemini/config/projects/*.json."""
    projects_dir = (config_home or antigravity_config_home()) / "projects"
    if not projects_dir.is_dir():
        return {}
    resolved_dir = projects_dir.resolve()
    projects: dict[str, AntigravityProject] = {}
    for entry in sorted(projects_dir.glob("*.json")):
        try:
            if entry.is_symlink() or not entry.resolve().is_relative_to(resolved_dir):
                continue
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("sidecar"):
            continue
        pid = str(data.get("id") or "").strip()
        name = " ".join(str(data.get("name") or "").split())
        if not pid or not name:
            continue
        roots: list[str] = []
        seen_roots: set[str] = set()
        resources = (data.get("projectResources") or {}).get("resources") if isinstance(data.get("projectResources"), dict) else None
        if isinstance(resources, list):
            for item in resources:
                if not isinstance(item, dict):
                    continue
                git_folder = item.get("gitFolder") if isinstance(item.get("gitFolder"), dict) else {}
                uri = git_folder.get("folderUri") or item.get("folderUri")
                local = file_uri_to_path(uri)
                if local and local not in seen_roots:
                    seen_roots.add(local)
                    roots.append(local)
        projects[pid] = AntigravityProject(pid, name, tuple(roots))
    return projects


def create_antigravity_project(project_id: str, name: str, root: Path, config_home: Path | None = None) -> AntigravityProject:
    """Create a native Antigravity project JSON shared by agy CLI and Antigravity Desktop."""
    projects_dir = (config_home or antigravity_config_home()) / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir = projects_dir.resolve()
    target_path = projects_dir / f"{project_id}.json"
    if target_path.exists():
        existing = load_antigravity_projects(config_home).get(project_id)
        if existing is not None:
            return existing
    resolved_root = Path(root).expanduser().resolve()
    payload = {
        "id": project_id,
        "name": name.strip(),
        "projectResources": {
            "resources": [
                {"folderUri": resolved_root.as_uri()},
            ],
        },
        "isWorkspaceOnly": False,
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=resolved_dir,
                                         prefix="project-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, target_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return AntigravityProject(project_id, name.strip(), (str(resolved_root),))


def _unescape_pbtxt_string(raw: str) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    simple = {"n": b"\n", "r": b"\r", "t": b"\t", "\\": b"\\", '"': b'"', "'": b"'"}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in simple:
                out.extend(simple[nxt])
                i += 2
                continue
            if nxt in "01234567":
                digits = nxt
                j = i + 2
                while j < min(n, i + 4) and raw[j] in "01234567":
                    digits += raw[j]
                    j += 1
                out.append(int(digits, 8) & 0xFF)
                i = j
                continue
            if nxt == "x" and i + 3 < n:
                try:
                    out.append(int(raw[i + 2:i + 4], 16))
                    i += 4
                    continue
                except ValueError:
                    pass
            if nxt == "u" and i + 5 < n:
                try:
                    out.extend(chr(int(raw[i + 2:i + 6], 16)).encode("utf-8"))
                    i += 6
                    continue
                except ValueError:
                    pass
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def read_annotation(home: Path, conversation_id: str) -> dict[str, object]:
    """Read optional user annotations (custom title, archived flag) from annotations/<id>.pbtxt."""
    ann_dir = Path(home) / "annotations"
    ann_file = ann_dir / f"{conversation_id}.pbtxt"
    try:
        if not ann_file.is_file() or ann_file.is_symlink() or not ann_file.resolve().is_relative_to(ann_dir.resolve()):
            return {}
        text = ann_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    result: dict[str, object] = {}
    title_match = re.search(r'(?:^|\s)title\s*:\s*"((?:\\.|[^"\\])*)"', text)
    if title_match:
        result["title"] = _unescape_pbtxt_string(title_match.group(1))
    archived_match = re.search(r"(?:^|\s)archived\s*:\s*(true|false)\b", text, re.IGNORECASE)
    if archived_match:
        result["archived"] = archived_match.group(1).lower() == "true"
    return result


def is_presence_locked(home: Path, conversation_id: str) -> bool:
    """Check whether Antigravity Desktop or agy currently holds presence/<id>.lock."""
    if sys.platform == "win32":
        return False
    import fcntl

    lock_dir = Path(home) / "presence"
    lock_file = lock_dir / f"{conversation_id}.lock"
    try:
        if not lock_file.is_file() or lock_file.is_symlink() or not lock_file.resolve().is_relative_to(lock_dir.resolve()):
            return False
        fd = os.open(lock_file, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    except OSError:
        return False
    finally:
        os.close(fd)


def select_primary_cwd(paths: list[str], project: AntigravityProject | None = None) -> str:
    """Choose the true project folder when Antigravity records parent + child workspace URIs."""
    unique: list[str] = []
    seen: set[str] = set()
    for path in paths:
        cleaned = path.strip() if isinstance(path, str) else ""
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique.append(cleaned)
    if project and project.roots:
        project_real = {_canonical_path(root): root for root in project.roots}
        for path in unique:
            if _canonical_path(path) in project_real:
                return project_real[_canonical_path(path)]
        for root in project.roots:
            if Path(root).is_dir():
                return root
        return project.roots[0]
    if not unique:
        return ""
    existing = [p for p in unique if Path(p).is_dir()]
    candidates = existing or unique
    # Drop strict ancestor folders when a deeper child workspace (e.g. Tiny4Linux under linux) is also present.
    canon = [(p, Path(_canonical_path(p))) for p in candidates]
    specific = [
        p for p, cp in canon
        if not any(other_cp != cp and other_cp.is_relative_to(cp) for _other_p, other_cp in canon)
    ]
    if specific:
        candidates = specific
    # Prefer a git repository root when multiple unrelated workspaces are attached.
    for path in candidates:
        if (Path(path) / ".git").exists():
            return path
    return candidates[0]


def _pb_strings(buf: bytes, *, max_depth: int = 2, depth: int = 0) -> list[tuple[int, int, str]]:
    """Extract UTF-8 length-delimited strings from protobuf wire bytes without external deps."""
    out: list[tuple[int, int, str]] = []
    i = 0
    n = len(buf)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return out
        else:
            break
        field = tag >> 3
        wt = tag & 7
        if wt == 0:
            while i < n and (buf[i] & 0x80):
                i += 1
            i += 1
        elif wt == 1:
            i += 8
        elif wt == 2:
            length = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return out
            else:
                break
            if length < 0 or i + length > n:
                break
            chunk = buf[i:i + length]
            i += length
            try:
                text = chunk.decode("utf-8")
                if text and all(ord(c) >= 32 or c in "\n\r\t" for c in text):
                    out.append((depth, field, text))
                    continue
            except UnicodeDecodeError:
                pass
            if depth < max_depth:
                out.extend(_pb_strings(chunk, max_depth=max_depth, depth=depth + 1))
        elif wt == 5:
            i += 4
        else:
            break
    return out


def _user_input_starts_goal(payload: bytes) -> bool:
    for depth, field, text in _pb_strings(payload, max_depth=2):
        if depth <= 1 and field == 2 and re.match(r"^/goal(?:\s|$)", text.lstrip()):
            return True
    return False


def _system_message_starts_goal(payload: bytes) -> bool:
    for _depth, _field, text in _pb_strings(payload, max_depth=3):
        if text.lstrip().startswith("The user has marked this task with /goal"):
            return True
    return False


def read_terminal_status(db_file: Path) -> str | None:
    """Return a terminal error only when it is the latest persisted step."""
    try:
        st = db_file.stat()
        wal = db_file.with_name(db_file.name + "-wal")
        try:
            wst = wal.stat()
            wal_sig = (wst.st_size, wst.st_mtime_ns)
        except OSError:
            wal_sig = (0, 0)
        key = (str(db_file), st.st_ino, st.st_size, st.st_mtime_ns, wal_sig)
        if key in _terminal_status_cache:
            return _terminal_status_cache[key]
        with closing(sqlite3.connect(f"file:{quote(str(db_file))}?mode=ro", uri=True, timeout=1)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(steps)")}
            if not {"idx", "step_type", "step_payload"} <= columns:
                return None
            row = db.execute("SELECT step_type, step_payload FROM steps ORDER BY idx DESC LIMIT 1").fetchone()
        result = None
        if row and row[0] == 17 and isinstance(row[1], (bytes, bytearray)):
            quota = any(marker.search(row[1]) for marker in _QUOTA_ERROR_MARKERS)
            result = "Stopped by quota" if quota else "Error"
        if len(_terminal_status_cache) > 5000:
            _terminal_status_cache.clear()
        _terminal_status_cache[key] = result
        return result
    except (OSError, sqlite3.Error, ValueError):
        return None


def read_goal_status(db_file: Path, run_status: str = "") -> str:
    """Infer Antigravity /goal status from persisted conversation steps (read-only, cached)."""
    try:
        st = db_file.stat()
    except OSError:
        return "Unavailable"
    wal_file = db_file.with_name(db_file.name + "-wal")
    try:
        wst = wal_file.stat()
        wal_sig = (wst.st_size, wst.st_mtime_ns)
    except OSError:
        wal_sig = (0, 0)
    cache_key = (str(db_file), (st.st_ino, st.st_size, st.st_mtime_ns), wal_sig, run_status)
    cached = _goal_status_cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        with closing(sqlite3.connect(f"file:{quote(str(db_file))}?mode=ro", uri=True, timeout=1)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(steps)")}
            if not {"idx", "step_type", "step_payload"} <= columns:
                return "Unavailable"
            rows = db.execute(
                "SELECT step_type, step_payload FROM steps WHERE step_type IN (14, 15, 17, 101) ORDER BY idx ASC"
            ).fetchall()
    except (sqlite3.Error, OSError):
        return "Unavailable"

    state = "No goal"
    for step_type, payload in rows:
        if not isinstance(payload, (bytes, bytearray)):
            continue
        raw = bytes(payload)
        if step_type == 14:
            if _user_input_starts_goal(raw):
                state = "Active"
        elif step_type == 101:
            if _system_message_starts_goal(raw):
                state = "Active"
        elif step_type == 15 and state != "No goal":
            if b"<!-- GOAL_COMPLETE -->" in raw:
                state = "Complete"
            elif b"<!-- GOAL_CANCELLED -->" in raw:
                state = "No goal"
        elif step_type == 17 and state in {"Active", "Paused", "Error", "Stopped by quota"}:
            lowered = raw.lower()
            if (b"resource_exhausted" in lowered or b"quota" in lowered
                    or b"rate limit" in lowered or b"429" in lowered):
                state = "Stopped by quota"
            else:
                state = "Error"

    if state in {"No goal", "Complete"}:
        result = state
    elif run_status == "CASCADE_RUN_STATUS_RUNNING":
        result = "Active"
    elif state in {"Stopped by quota", "Error"}:
        result = state
    else:
        result = "Paused"

    if len(_goal_status_cache) > 5000:
        _goal_status_cache.clear()
    _goal_status_cache[cache_key] = result
    return result


def match_window_session(window_title: str, desktop_sessions: list) -> object | None:
    """Match an Antigravity Desktop window title (often ellipsized) to its active Desktop session."""
    if not desktop_sessions:
        return None
    raw = (window_title or "").strip()
    active = [s for s in desktop_sessions if s.status == "Open in Antigravity Desktop"]
    candidates = active or desktop_sessions
    prefix = re.sub(r"(?:\.{3}|…)\s*$", "", raw).strip()
    if prefix and prefix.lower() != "antigravity":
        exact = [s for s in candidates if s.title == raw]
        if len(exact) == 1:
            return exact[0]
        prefixed = [s for s in candidates if s.title.startswith(prefix)]
        if len(prefixed) == 1:
            return prefixed[0]
        if len(prefixed) > 1:
            active_prefixed = [s for s in prefixed if s.status == "Open in Antigravity Desktop"]
            if len(active_prefixed) == 1:
                return active_prefixed[0]
    if len(active) == 1:
        return active[0]
    return None


def discover_antigravity(explicit: str | None = None) -> str:
    return discover_google_cli("antigravity", explicit)


def looks_like_antigravity_cli(path: str) -> bool:
    """Skip live agy usage calls for synthetic test scripts unless explicitly mocked."""
    candidate = Path(path)
    if not candidate.exists():
        return False
    return candidate.name.lower() in {"agy", "agy.exe", "agy.cmd"}


def _window_minutes(window: str) -> int:
    lowered = window.strip().lower()
    if lowered in {"5h", "five_hour", "five-hour"}:
        return 300
    if lowered in {"weekly", "week", "7d"}:
        return 10080
    match = re.fullmatch(r"(\d+)\s*([dhm])", lowered)
    if match:
        amount = int(match.group(1))
        factor = {"d": 1440, "h": 60, "m": 1}[match.group(2)]
        if amount > 0:
            return amount * factor
    raise RuntimeError(f"Antigravity usage has an unsupported quota window {window!r}; no recovery assumed.")


def _short_group_name(name: str) -> str:
    lowered = name.strip().lower()
    if lowered.startswith("gemini"):
        return "Gemini"
    if "claude" in lowered and "gpt" in lowered:
        return "Claude/GPT"
    return name.strip() or "Antigravity"


def _bucket_label(group_name: str, window_mins: int, bucket_name: str) -> str:
    group = _short_group_name(group_name)
    if window_mins == 300:
        period = "5-hour"
    elif window_mins == 10080:
        period = "Weekly"
    elif bucket_name.strip():
        period = bucket_name.strip()
    else:
        period = f"{window_mins}-minute"
    return f"{group} {period}"


def _parse_reset_time(raw: object, used_percent: float) -> int:
    if raw is None or raw == "":
        if used_percent == 0:
            return 0
        raise RuntimeError("Antigravity usage is missing a reset timestamp; no recovery assumed.")
    if not isinstance(raw, str):
        raise RuntimeError("Antigravity usage has an invalid reset timestamp; no recovery assumed.")
    text = raw.strip()
    # Normalize optional sub-microsecond precision for Python 3.10 compatibility.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeError("Antigravity usage has an unreadable reset timestamp; no recovery assumed.") from exc
    if parsed.tzinfo is None:
        raise RuntimeError("Antigravity usage reset timestamp is missing timezone info; no recovery assumed.")
    stamp = int(parsed.timestamp())
    if stamp <= 0:
        if used_percent == 0:
            return 0
        raise RuntimeError("Antigravity usage reported an unstarted reset timestamp with non-zero usage; no recovery assumed.")
    return stamp


def _used_percent_from_fraction(fraction: object) -> float:
    if type(fraction) not in (int, float) or not math.isfinite(fraction):
        raise RuntimeError("Antigravity usage has an invalid remaining fraction; no recovery assumed.")
    value = float(fraction)
    if value < -1e-6 or value > 1.0 + 1e-6:
        raise RuntimeError("Antigravity usage remaining fraction is out of range; no recovery assumed.")
    if value <= 0.0:
        return 100.0
    if value >= 1.0:
        return 0.0
    # Never round a tiny positive remainder up to 100% (false exhaustion).
    return min(99.9, max(0.1, round((1.0 - value) * 100.0, 1)))


def parse_antigravity_usage(value: object) -> Quota:
    """Parse `agy usage --json` output into Recharge's Quota model."""
    if not isinstance(value, dict):
        raise RuntimeError("Antigravity usage returned an invalid JSON payload; no recovery assumed.")
    status = value.get("status")
    if status != "SUCCESS":
        error = value.get("error")
        detail = f": {error}" if isinstance(error, str) and error.strip() else ""
        raise RuntimeError(f"Antigravity usage failed{detail}. Check agy login and agy usage --json.")
    command = value.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise RuntimeError("Antigravity usage returned an unexpected command payload; no recovery assumed.")
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise RuntimeError("Antigravity usage returned no quota groups; no recovery assumed.")

    windows: list[RateWindow] = []
    active_by_group: dict[str, list[RateWindow]] = {}
    for group in groups:
        if not isinstance(group, dict):
            raise RuntimeError("Antigravity usage contains a malformed quota group; no recovery assumed.")
        group_name = str(group.get("name") or "").strip()
        short_group = _short_group_name(group_name)
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            raise RuntimeError("Antigravity usage group is missing buckets; no recovery assumed.")
        group_windows: list[RateWindow] = []
        for bucket in buckets:
            if not isinstance(bucket, dict):
                raise RuntimeError("Antigravity usage contains a malformed bucket; no recovery assumed.")
            raw_window = bucket.get("window")
            if not isinstance(raw_window, str) or not raw_window.strip():
                raise RuntimeError("Antigravity usage bucket is missing its window; no recovery assumed.")
            duration_mins = _window_minutes(raw_window)
            label = _bucket_label(group_name, duration_mins, str(bucket.get("name") or ""))
            if bucket.get("disabled") is True:
                # Antigravity marks a shorter bucket (for example 5h) disabled with no
                # reset_time when its enclosing weekly limit is hit or the tier omits it.
                # Retain the bucket as disabled so the dashboard still shows it honestly.
                raw_fraction = bucket.get("remaining_fraction")
                try:
                    used = _used_percent_from_fraction(raw_fraction) if raw_fraction is not None else 100.0
                except RuntimeError:
                    used = 100.0
                raw_reset = bucket.get("reset_time")
                try:
                    resets_at = _parse_reset_time(raw_reset, 0.0) if raw_reset else 0
                except RuntimeError:
                    resets_at = 0
                group_windows.append(RateWindow(used, duration_mins, resets_at, label, group=short_group, disabled=True))
                continue
            used = _used_percent_from_fraction(bucket.get("remaining_fraction"))
            resets_at = _parse_reset_time(bucket.get("reset_time"), used)
            window = RateWindow(used, duration_mins, resets_at, label, group=short_group)
            group_windows.append(window)
            active_by_group.setdefault(short_group, []).append(window)
        # Present shorter windows (5h) before longer windows (weekly) within each group.
        group_windows.sort(key=lambda item: item.window_duration_mins)
        windows.extend(group_windows)

    if not active_by_group:
        raise RuntimeError("Antigravity usage returned no active quota windows; no recovery assumed.")

    all_groups_exhausted = all(any(w.used_percent >= 100 for w in gw) for gw in active_by_group.values())
    return Quota(
        plan_type="Antigravity",
        primary=windows[0],
        secondary=windows[1] if len(windows) > 1 else None,
        rate_limit_reached=all_groups_exhausted,
        additional=tuple(windows[2:]),
    )


def matching_reset_at(quota: Quota, banner_text: str = "") -> int | None:
    """Return an exhausted bucket reset only when it applies to the banner's model group.

    Antigravity reports independent Gemini and Claude/GPT model groups. An
    exhausted weekly limit in one group must not push a wrapped terminal's
    explicit reset time for another group days into the future.
    """
    from .quota import active_quota_windows, exhausted_windows

    exhausted = exhausted_windows(quota)
    if not exhausted:
        return None
    lowered = banner_text.lower()
    if "claude" in lowered or "gpt" in lowered or "opus" in lowered or "sonnet" in lowered:
        matched = [w for w in exhausted if "claude" in (w.group or w.label).lower() or "gpt" in (w.group or w.label).lower()]
        return max((w.resets_at for w in matched if w.resets_at), default=None)
    if "gemini" in lowered:
        matched = [w for w in exhausted if "gemini" in (w.group or w.label).lower()]
        return max((w.resets_at for w in matched if w.resets_at), default=None)
    # Without a model-group hint, do not apply a different group's exhaustion
    # when multiple groups exist and at least one group still has capacity.
    groups = {(w.group or w.label.split()[0]).lower() for w in active_quota_windows(quota) if (w.group or w.label)}
    exhausted_groups = {(w.group or w.label.split()[0]).lower() for w in exhausted if (w.group or w.label)}
    if len(groups) > 1 and exhausted_groups != groups:
        return None
    return max((w.resets_at for w in exhausted if w.resets_at), default=None)


def fetch_antigravity_quota(antigravity_path: str | None = None, timeout: float = 30) -> Quota:
    executable = discover_antigravity(antigravity_path)
    try:
        result = subprocess.run(
            [executable, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Antigravity usage timed out; no recovery assumed.") from None
    stdout = result.stdout.strip()
    if result.returncode:
        if stdout:
            try:
                payload = json.loads(stdout)
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("error"), str) and payload["error"].strip():
                raise RuntimeError(f"Antigravity usage failed: {payload['error'].strip()[:240]}")
        raise RuntimeError("Cannot read Antigravity quota. Sign in with agy and check agy usage --json.")
    try:
        value = json.loads(stdout)
    except (ValueError, TypeError):
        raise RuntimeError("Antigravity usage returned invalid JSON; no recovery assumed.") from None
    return parse_antigravity_usage(value)
