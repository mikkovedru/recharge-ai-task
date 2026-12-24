"""Discover selectable Codex chats and provider-specific desktop windows."""
from __future__ import annotations

import json
import math
import os
import socket
import sqlite3
import stat
import struct
import sys
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from urllib.parse import quote
from . import __version__
from .domain.models import RecoveryPolicy, SessionIdentity, SessionSnapshot
from .domain.statuses import TaskStatus, parse_task_status, status_label
from .recovery_rules import valid_status
from .codex_ipc import desktop_connection_error


@dataclass(frozen=True)
class Target:
    kind: str
    id: str
    title: str
    instance: str = ""
    pid: int | None = None
    endpoint: str = ""
    deeplink: str = ""
    cwd: str = ""
    status: str = ""
    owner_id: str = ""
    desktop_available: bool | None = None
    routing_error: str = ""
    task_status: str = status_label(TaskStatus.UNAVAILABLE)
    goal_status: str = status_label(TaskStatus.UNAVAILABLE)
    # None marks legacy selections; the GUI persists explicit booleans.
    send_prompt: bool | None = None
    send_goal: bool | None = None
    project_name: str = ""
    workspace_name: str = ""
    last_active_at: float | None = None
    custom_prompt: str | None = None
    custom_prompt_once: str = ""
    # None inherits the global default; -1 explicitly allows unlimited sends.
    prompt_limit: int | None = None
    goal_limit: int | None = None
    provider: str = "codex"
    new_chat: dict | None = None
    tracking_key: str = ""

    @property
    def identity(self) -> SessionIdentity:
        return SessionIdentity(
            provider=self.provider,
            kind=self.kind,
            id=self.id,
            instance=self.instance,
            tracking_key=self.tracking_key,
        )

    @property
    def snapshot(self) -> SessionSnapshot:
        return SessionSnapshot(
            identity=self.identity,
            title=self.title,
            pid=self.pid,
            endpoint=self.endpoint,
            deeplink=self.deeplink,
            cwd=self.cwd,
            status=self.status,
            owner_id=self.owner_id,
            desktop_available=self.desktop_available,
            routing_error=self.routing_error,
            task_status=self.task_status,
            goal_status=self.goal_status,
            project_name=self.project_name,
            workspace_name=self.workspace_name,
            last_active_at=self.last_active_at,
            new_chat=self.new_chat,
        )

    @property
    def policy(self) -> RecoveryPolicy:
        return RecoveryPolicy(
            send_prompt=self.send_prompt,
            send_goal=self.send_goal,
            custom_prompt=self.custom_prompt,
            custom_prompt_once=self.custom_prompt_once,
            prompt_limit=self.prompt_limit,
            goal_limit=self.goal_limit,
        )

    @classmethod
    def from_parts(cls, snapshot: SessionSnapshot, policy: RecoveryPolicy | None = None) -> Target:
        effective = RecoveryPolicy() if policy is None else policy
        identity = snapshot.identity
        return cls(
            kind=identity.kind,
            id=identity.id,
            title=snapshot.title,
            instance=identity.instance,
            pid=snapshot.pid,
            endpoint=snapshot.endpoint,
            deeplink=snapshot.deeplink,
            cwd=snapshot.cwd,
            status=snapshot.status,
            owner_id=snapshot.owner_id,
            desktop_available=snapshot.desktop_available,
            routing_error=snapshot.routing_error,
            task_status=snapshot.task_status,
            goal_status=snapshot.goal_status,
            send_prompt=effective.send_prompt,
            send_goal=effective.send_goal,
            project_name=snapshot.project_name,
            workspace_name=snapshot.workspace_name,
            last_active_at=snapshot.last_active_at,
            custom_prompt=effective.custom_prompt,
            custom_prompt_once=effective.custom_prompt_once,
            prompt_limit=effective.prompt_limit,
            goal_limit=effective.goal_limit,
            provider=identity.provider,
            new_chat=snapshot.new_chat,
            tracking_key=identity.tracking_key,
        )

    def with_policy(self, policy: RecoveryPolicy | None) -> Target:
        return self if policy is None else replace(self, **policy.to_dict())

    def with_snapshot(self, snapshot: SessionSnapshot, *, allow_rekey: bool = False) -> Target:
        if not allow_rekey and snapshot.identity.key != self.identity.key:
            raise ValueError(
                f"Snapshot identity mismatch: {snapshot.identity.key!r} != {self.identity.key!r}"
            )
        return Target.from_parts(snapshot, self.policy)

    def with_preferences(self, saved):
        if saved is None:
            return self
        if isinstance(saved, RecoveryPolicy):
            policy = saved
        elif hasattr(saved, "policy") and isinstance(saved.policy, RecoveryPolicy):
            policy = saved.policy
        else:
            policy = RecoveryPolicy.from_dict({
                name: getattr(saved, name)
                for name in RecoveryPolicy.__dataclass_fields__
                if hasattr(saved, name)
            })
        return self.with_policy(policy)

    def signal_actions(self, legacy_goal=False):
        return self.policy.signal_actions(self.identity, legacy_goal=legacy_goal)

    @property
    def key(self):
        return self.identity.key

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(**{key: value[key] for key in cls.__dataclass_fields__ if key in value})


@dataclass
class Inventory:
    targets: list[Target] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    providers: tuple[str, ...] = ()
    provider_warnings: dict[str, list[str]] = field(default_factory=dict)
    installed_providers: tuple[str, ...] | None = None
    provider_details: dict[str, str] = field(default_factory=dict)


def codex_home():
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def _activity_timestamp(record):
    # App-server v2 uses seconds. Recent state databases also retain milliseconds.
    for key, divisor in (("updated_at_ms", 1000), ("updatedAt", 1), ("updated_at", 1)):
        value = record.get(key)
        if type(value) not in (int, float):
            continue
        timestamp = value / divisor
        if math.isfinite(timestamp) and 0 < timestamp < 253402300800:
            return timestamp
    return None


def _thread_target(record, home, ipc):
    thread_id = record["id"]
    return Target("thread", thread_id, record.get("name") or record.get("title") or thread_id,
        instance=str(home), endpoint=ipc,
        deeplink=f"codex://threads/{quote(thread_id, safe='')}", cwd=record.get("cwd", ""),
        status="Saved chat", task_status=task_status(record.get("status")),
        last_active_at=_activity_timestamp(record))


def task_status(value):
    if not isinstance(value, dict):
        return status_label(TaskStatus.UNAVAILABLE)
    kind = value.get("type")
    if kind == "active":
        flags = value.get("activeFlags") or []
        waiting = [status_label(status) for flag, status in (
            ("waitingOnApproval", TaskStatus.WAITING_FOR_APPROVAL),
            ("waitingOnUserInput", TaskStatus.WAITING_FOR_INPUT),
        ) if flag in flags]
        return " / ".join(waiting) if waiting else status_label(TaskStatus.RUNNING)
    if not valid_status(kind):
        return status_label(TaskStatus.UNAVAILABLE)
    parsed = parse_task_status(kind)
    return status_label(parsed) if parsed != TaskStatus.UNKNOWN else kind


def goal_status(value):
    if not valid_status(value):
        return status_label(TaskStatus.UNAVAILABLE)
    parsed = parse_task_status(value)
    return status_label(parsed) if parsed != TaskStatus.UNKNOWN else value


def _saved_goals(home):
    """Read only persisted goal statuses. None means this schema is unavailable."""
    databases = sorted((p for p in home.glob("goals_*.sqlite")
        if p.stem.split("_")[-1].isdigit()),
        key=lambda p: int(p.stem.split("_")[-1]), reverse=True)
    for database in databases:
        with closing(sqlite3.connect(f"file:{quote(str(database))}?mode=ro", uri=True, timeout=1)) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(thread_goals)")}
            if not {"thread_id", "status"} <= columns:
                continue
            return dict(db.execute("SELECT thread_id,status FROM thread_goals"))
    return None


class DaemonControlSocket(Exception):
    """The daemon supervisor has a control protocol, not metadata WebSocket RPC."""


def daemon_socket_directory():
    return Path(f"/tmp/codex-daemon-{os.getuid()}")


def _daemon_control_peer(connection):
    """Identify a management listener by its kernel-provided peer process."""
    if not sys.platform.startswith("linux") or not hasattr(socket, "SO_PEERCRED"):
        return False
    pid, uid, _gid = struct.unpack("3i", connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    if uid != os.getuid():
        raise OSError("Codex metadata peer is not owned by this user")
    process = Path("/proc") / str(pid)
    try:
        executable = Path(os.readlink(process / "exe")).name.removesuffix(" (deleted)")
        arguments = [os.fsdecode(value) for value in (process / "cmdline").read_bytes().split(b"\0") if value]
    except OSError:
        return False  # Unknown peers retain normal validation and visible failures.
    return executable == "codex" and any(
        pair == ["app-server", "daemon"] for pair in
        (arguments[index:index + 2] for index in range(1, len(arguments) - 1)))


class AppServer:
    """Connect to an existing daemon. Never launch a second server."""
    def __init__(self, path, *, experimental=False):
        self.path = path
        self.experimental = experimental
        self.counter = 0
        self.connection = None

    def __enter__(self):
        import websocket
        info = Path(self.path).stat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("Control socket is not owned by this user")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(4)
        try:
            sock.connect(self.path)
            if _daemon_control_peer(sock):
                raise DaemonControlSocket("Codex daemon management socket")
            self.connection = websocket.create_connection("ws://localhost/", socket=sock,
                timeout=4, suppress_origin=True)
            params = {"clientInfo": {"name": "recharge-ai-task", "version": __version__}}
            if self.experimental:
                params["capabilities"] = {"experimentalApi": True}
            init = self.call("initialize", params)
            self.home = Path(init["codexHome"])
            self.connection.send(json.dumps({"method": "initialized"}))
        except Exception:
            sock.close()
            if self.connection:
                self.connection.close()
            raise
        return self

    def __exit__(self, *_):
        self.connection.close()

    def call(self, method, params):
        import time
        self.counter += 1
        self.connection.send(json.dumps({"id": self.counter, "method": method, "params": params}))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.connection.settimeout(max(.01, deadline - time.monotonic()))
            response = json.loads(self.connection.recv())
            if response.get("id") == self.counter:
                if "error" in response:
                    raise RuntimeError(response["error"]["message"])
                return response["result"]
        raise TimeoutError("Codex metadata request timed out")

    def threads(self):
        cursor = None
        seen = set()
        records = []
        while True:
            response = self.call("thread/list", {"limit": 100, "cursor": cursor,
                "sortKey": "updated_at", "useStateDbOnly": True,
                "sourceKinds": ["cli", "vscode", "appServer", "exec", "unknown"]})
            records.extend(response["data"])
            cursor = response.get("nextCursor")
            if not cursor:
                return records
            if cursor in seen:
                raise RuntimeError("Codex returned a repeated pagination cursor")
            seen.add(cursor)


def _saved_threads(home):
    # SQLite is a read-only fallback, with column checks for schema changes.
    # Ignore copies such as state_5.backup.sqlite like the other state readers.
    databases = sorted((p for p in home.glob("state_*.sqlite") if p.stem.split("_")[-1].isdigit()),
        key=lambda p: int(p.stem.split("_")[-1]), reverse=True)
    for database in databases:
        with closing(sqlite3.connect(f"file:{quote(str(database))}?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if not {"id", "title", "archived"} <= columns:
                continue
            fields = [name for name in (
                "id", "name", "title", "cwd", "source", "thread_source",
                "attached_thread_parent_id", "updated_at", "updated_at_ms",
            ) if name in columns]
            order = "updated_at DESC" if "updated_at" in columns else "id"
            records = [dict(row) for row in db.execute(
                f"SELECT {','.join(fields)} FROM threads WHERE archived=0 ORDER BY {order}")]
            return [
                r for r in records
                if not str(r.get("source", "")).startswith('{"subagent"')
                and str(r.get("thread_source") or "").strip().lower() not in {"subagent", "guardian_review"}
                and not r.get("attached_thread_parent_id")
            ]
    return []


_CODEX_GLOBAL_STATE_KEYS = (
    "local-projects",
    "thread-project-assignments",
    "thread-project-membership-host-ids",
    "projectless-thread-ids",
    "app-server-project-id-by-legacy-project-id-by-host",
)


def read_codex_global_state(home):
    """Read Codex global state from .codex-global-state.sqlite (preferred) and .codex-global-state.json."""
    home = Path(home)
    state = {}
    json_file = home / ".codex-global-state.json"
    sqlite_file = home / ".codex-global-state.sqlite"
    json_error = None
    if json_file.exists():
        try:
            loaded = json.loads(json_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("Unsupported Codex project state")
            state.update(loaded)
        except Exception as exc:
            json_error = exc
    sqlite_loaded = False
    if sqlite_file.is_file():
        with closing(sqlite3.connect(f"file:{quote(str(sqlite_file))}?mode=ro", uri=True, timeout=1)) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(settings)")}
            if {"scope", "key", "value"} <= columns:
                placeholders = ",".join("?" for _ in _CODEX_GLOBAL_STATE_KEYS)
                rows = db.execute(
                    f"SELECT key, value FROM settings WHERE scope='global' AND key IN ({placeholders})",
                    _CODEX_GLOBAL_STATE_KEYS,
                ).fetchall()
                for key, raw_value in rows:
                    if isinstance(raw_value, str):
                        state[key] = json.loads(raw_value)
                sqlite_loaded = True
    if json_error is not None and not sqlite_loaded:
        raise json_error
    return state


def _saved_project_names(home):
    """Read Codex's project labels and explicit memberships, never infer from cwd.

    Newer backends persist projects and thread membership in SQLite. Desktop
    releases also retain legacy assignments in their global state during the
    migration; those assignments are necessary even with a projects table.
    """
    names, memberships = None, {}
    databases = sorted((p for p in home.glob("state_*.sqlite")
        if p.stem.split("_")[-1].isdigit()),
        key=lambda p: int(p.stem.split("_")[-1]), reverse=True)
    for database in databases:
        with closing(sqlite3.connect(f"file:{quote(str(database))}?mode=ro", uri=True, timeout=1)) as db:
            projects = {r[1] for r in db.execute("PRAGMA table_info(projects)")}
            threads = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            if not {"id", "name"} <= projects:
                continue
            names = dict(db.execute("SELECT id,name FROM projects"))
            if {"id", "project_id"} <= threads:
                memberships = dict(db.execute("SELECT id,project_id FROM threads WHERE project_id IS NOT NULL"))
            break
    state = read_codex_global_state(home)
    def mapping(value):
        return value if isinstance(value, dict) else {}
    projects = mapping(state.get("local-projects"))
    assignments = mapping(state.get("thread-project-assignments"))
    hosts = mapping(state.get("thread-project-membership-host-ids"))
    migrations = mapping(mapping(state.get("app-server-project-id-by-legacy-project-id-by-host")).get(f"local:{home}"))
    result = {}
    for thread_id, assignment in assignments.items():
        if not isinstance(assignment, dict) or assignment.get("projectKind") != "local" or hosts.get(thread_id, "local") != "local":
            continue
        project_id = assignment.get("projectId")
        if not isinstance(project_id, str):
            continue
        if names is not None:
            name = names.get(migrations.get(project_id, project_id), "")
        else:
            name = mapping(projects.get(project_id)).get("name", "")
        if isinstance(name, str):
            result[thread_id] = name
    # Explicit projectless decisions override old desktop assignments. Native
    # memberships take precedence when a chat has since moved to a new project.
    projectless = state.get("projectless-thread-ids", [])
    if isinstance(projectless, list):
        for thread_id in projectless:
            if isinstance(thread_id, str):
                result[thread_id] = ""
    for thread_id, project_id in memberships.items():
        name = (names or {}).get(project_id, "")
        result[thread_id] = name if isinstance(name, str) else ""
    return result


def discover_windows(provider="codex", *, x11=False):
    if provider not in ("codex", "claude", "antigravity"):
        raise ValueError("Unknown AI provider")
    if sys.platform.startswith("linux"):
        from .display_session import is_wayland
        if is_wayland() and not x11:
            from .wayland_input import discover_windows as accessible_windows
            native_error = None
            try:
                native = accessible_windows(provider)
            except (ImportError, RuntimeError) as exc:
                native, native_error = [], exc
            compatibility = []
            if os.environ.get("DISPLAY"):
                try:
                    compatibility = discover_windows(provider, x11=True)
                except Exception:
                    pass  # XWayland is optional; native discovery is independent.
            if native_error is not None and not compatibility:
                raise native_error
            # Keep XWayland windows on their proven input path even if the app
            # also exports AT-SPI. Native composers need not implement editing.
            compatibility_pids = {window.pid for window in compatibility}
            return compatibility + [window for window in native if window.pid not in compatibility_pids]
        from Xlib import display
        connection = display.Display()
        try:
            root = connection.screen().root
            prop = root.get_full_property(connection.intern_atom("_NET_CLIENT_LIST"), 0)
            windows = []
            for xid in ([] if prop is None else prop.value):
                try:
                    window = connection.create_resource_object("window", int(xid))
                    wmclass = " ".join(window.get_wm_class() or ())
                    # Match application identity, never generic title text (browsers etc.).
                    identities = {part.lower() for part in (window.get_wm_class() or ())}
                    matched = (bool(identities & {"claude", "claude-desktop", "claude desktop", "com.anthropic.claudefordesktop"})
                               if provider == "claude" else
                               bool(identities & {"antigravity", "antigravity-ide", "google-antigravity"})
                               if provider == "antigravity" else
                               any(token in wmclass.lower() for token in ("chatgpt", "codex")))
                    if not matched or "recharge-ai-task" in wmclass.lower():
                        continue
                    pid_prop = window.get_full_property(connection.intern_atom("_NET_WM_PID"), 0)
                    pid = int(pid_prop.value[0]) if pid_prop is not None else None
                    name = window.get_full_property(connection.intern_atom("_NET_WM_NAME"), 0)
                    title = name.value.decode("utf-8", errors="replace") if name is not None else window.get_wm_name() or wmclass
                    windows.append(Target("window", str(int(xid)), title,
                        instance=f"{os.environ.get('DISPLAY', '')}:{pid}", pid=pid,
                        status="Current chat in this window", provider=provider))
                except Exception:
                    continue  # A window can close while inventory is being read.
            return windows
        finally:
            connection.close()
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        windows = []
        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def callback(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            # Query process executable to avoid matching a browser's page title.
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            process = kernel32.OpenProcess(0x1000, False, pid.value)
            if not process:
                return True
            try:
                buf = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(buf))
                if not kernel32.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size)):
                    return True
                expected = {"claude"} if provider == "claude" else {"antigravity"} if provider == "antigravity" else {"codex", "chatgpt"}
                if Path(buf.value).stem.lower() not in expected:
                    return True
            finally:
                kernel32.CloseHandle(process)
            title = ctypes.create_unicode_buffer(user32.GetWindowTextLengthW(hwnd) + 1)
            user32.GetWindowTextW(hwnd, title, len(title))
            windows.append(Target("window", str(hwnd), title.value,
                instance=f"windows:{pid.value}", pid=pid.value, status="Current chat in this window", provider=provider))
            return True
        user32.EnumWindows(callback, 0)
        return windows
    raise RuntimeError("Window discovery supports Linux X11 and Windows")


def discover_homes(proc_root=Path("/proc")):
    homes = {codex_home().resolve()}
    # Each Codex profile can have a different CODEX_HOME. Read only that field
    # from same-user Codex processes; do not collect credentials or other env.
    if sys.platform.startswith("linux"):
        for process in proc_root.iterdir():
            if not process.name.isdigit():
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                # A Codex updated while running links to "codex (deleted)".
                executable = Path(os.readlink(process / "exe")).name.lower().removesuffix(" (deleted)")
                if executable not in {"codex", "chatgpt"}:
                    continue
                values = (process / "environ").read_bytes().split(b"\0")
                value = next((v.split(b"=", 1)[1] for v in values if v.startswith(b"CODEX_HOME=")), None)
                if value:
                    homes.add(Path(os.fsdecode(value)).resolve())
            except OSError:
                continue
    return homes


def discover_targets(provider="codex"):
    from dataclasses import replace
    from .codex_ipc import DesktopIPC
    inventory = Inventory()
    if provider == "gemini":
        from .session_catalog import discover_sessions
        return discover_sessions(provider)
    if provider == "opencode":
        from .session_catalog import discover_sessions
        return discover_sessions(provider)
    if provider == "muse":
        from .session_catalog import discover_sessions
        return discover_sessions(provider)
    try:
        inventory.targets.extend(discover_windows() if provider == "codex" else discover_windows(provider))
    except Exception as exc:
        inventory.warnings.append(f"Window discovery: {exc}")
    if provider in ("claude", "antigravity"):
        from .session_catalog import discover_sessions
        sessions = discover_sessions(provider)
        if provider == "antigravity" and inventory.targets and sessions.targets:
            from .antigravity import antigravity_app_home, match_window_session
            app_root = str(antigravity_app_home().resolve())
            desktop_sessions = [s for s in sessions.targets if s.instance == app_root]
            enriched = []
            for item in inventory.targets:
                if item.kind == "window":
                    matched = match_window_session(item.title, desktop_sessions)
                    if matched is not None:
                        item = replace(
                            item,
                            title=matched.title,
                            project_name=matched.project_name,
                            cwd=matched.cwd,
                            last_active_at=matched.last_active_at,
                            task_status=matched.task_status,
                            goal_status=matched.goal_status,
                        )
                enriched.append(item)
            inventory.targets = enriched
        inventory.targets.extend(sessions.targets)
        inventory.warnings.extend(sessions.warnings)
        return inventory
    if provider != "codex":
        raise ValueError("Unknown AI provider")
    homes = discover_homes()
    records_by_home = {}
    if sys.platform.startswith("linux"):
        directory = daemon_socket_directory()
        control_sockets = 0
        try:
            endpoints = list(directory.iterdir()) if directory.exists() else []
            for endpoint in endpoints:
                if not stat.S_ISSOCK(endpoint.stat().st_mode):
                    continue
                try:
                    with AppServer(str(endpoint)) as server:
                        home = server.home.resolve()
                        records_by_home[home] = server.threads()
                        homes.add(home)
                except DaemonControlSocket:
                    control_sockets += 1
                except Exception as exc:
                    inventory.warnings.append(f"Codex daemon metadata ({endpoint.name}): {exc}")
            if control_sockets and not records_by_home:
                inventory.warnings.append("Codex daemon management is running, but no metadata connection succeeded. "
                    "Using saved chat metadata; check that the app-server worker is running.")
        except OSError as exc:
            inventory.warnings.append(f"Control socket discovery: {exc}")
    for home in sorted(homes):
        ipc = str(home / "ipc/ipc.sock") if (home / "ipc/ipc.sock").exists() else ""
        records = records_by_home.get(home)
        if records is None:
            try:
                records = _saved_threads(home)
            except (OSError, sqlite3.Error, ValueError) as exc:
                records = []
                inventory.warnings.append(f"Saved chat discovery: {exc}")
        try:
            goals = _saved_goals(home)
        except (OSError, sqlite3.Error) as exc:
            goals = None
            inventory.warnings.append(f"Goal status unavailable: {exc}")
        try:
            project_names = _saved_project_names(home)
        except (OSError, sqlite3.Error, ValueError) as exc:
            project_names = {}
            inventory.warnings.append(f"Project names unavailable: {exc}")
        try:
            from .project_context import saved_workspace_names, workspace_name
            roots = saved_workspace_names(home)
            workspaces = {cwd: workspace_name(cwd, roots) for cwd in {r.get("cwd", "") for r in records}}
        except (OSError, sqlite3.Error, ValueError) as exc:
            workspaces = {}
            inventory.warnings.append(f"Workspace names unavailable: {exc}")
        targets = [replace(_thread_target(r, home, ipc), project_name=project_names.get(r["id"], ""),
                           workspace_name=workspaces.get(r.get("cwd", ""), "")) for r in records]
        if goals is not None:
            targets = [replace(t, goal_status=goal_status(goals[t.id]) if t.id in goals else status_label(TaskStatus.NO_GOAL))
                       for t in targets]
        if targets and sys.platform.startswith("linux"):
            try:
                with DesktopIPC(ipc or str(home / "ipc/ipc.sock"), timeout=3) as desktop:
                    ipc = str(home / "ipc/ipc.sock")
                    targets = [replace(t, endpoint=ipc) for t in targets]
                    targets = [replace(t, desktop_available=True, routing_error="") for t in targets]
                    for index, target in enumerate(targets):
                        try:
                            owner = desktop.owner(target.id)
                            targets[index] = replace(target, status="Open in desktop", owner_id=owner, task_status=status_label(TaskStatus.UNAVAILABLE))
                        except RuntimeError as exc:
                            if str(exc) != "no-client-found":
                                inventory.warnings.append(f"Desktop owner discovery: {exc}")
                                break
                    for index, target in enumerate(targets):
                        if not target.owner_id:
                            continue
                        try:
                            snapshot = desktop.status_snapshot(target.id, target.owner_id)
                            current_goal = target.goal_status
                            if snapshot["goal"] is not None:
                                # A cached completed goal must not hide a newer
                                # goal that is persisted but not yet hydrated.
                                if snapshot.get("goal_current") or parse_task_status(current_goal) in {
                                    TaskStatus.NO_GOAL, TaskStatus.UNAVAILABLE, TaskStatus.COMPLETED
                                }:
                                    current_goal = goal_status(snapshot["goal"])
                            elif goals is None and snapshot.get("goal_available"):
                                current_goal = status_label(TaskStatus.NO_GOAL)
                            targets[index] = replace(target,
                                task_status=task_status(snapshot["task"]), goal_status=current_goal)
                        except Exception as exc:
                            # A partial frame or timeout makes this connection unsafe
                            # to reuse. Preserve owner discovery and persisted goals.
                            inventory.warnings.append(f"Live task status unavailable: {exc}")
                            break
            except Exception as exc:
                detail = str(exc)
                targets = [replace(t, desktop_available=False, routing_error=detail,
                    status="Desktop unavailable", task_status=status_label(TaskStatus.DESKTOP_UNAVAILABLE)) for t in targets]
                inventory.warnings.append(f"Desktop routing: {detail}")
        # Native goal control from another connection updates shared persisted
        # state without notifying the desktop's cached goal immediately. Read
        # again after snapshots so that cache cannot hide the newer native state.
        try:
            fresh_goals = _saved_goals(home)
            if fresh_goals is not None:
                targets = [replace(target, goal_status=goal_status(fresh_goals[target.id]))
                           if target.id in fresh_goals else target for target in targets]
        except (OSError, sqlite3.Error) as exc:
            inventory.warnings.append(f"Latest goal status unavailable: {exc}")
        if not ipc:
            detail = desktop_connection_error(FileNotFoundError("No desktop routing socket for this profile"))
            targets = [replace(t, desktop_available=False, routing_error=detail,
                status="Desktop unavailable", task_status=status_label(TaskStatus.DESKTOP_UNAVAILABLE)) for t in targets]
        inventory.targets.extend(targets)
        if records and not ipc:
            inventory.warnings.append(f"Desktop routing unavailable for {home}; saved chats can be opened using their links.")
    return inventory
