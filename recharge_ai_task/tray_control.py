"""Same-user local control channel between the tray and its GTK windows."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import socketserver
import stat
import struct
import threading

from .config import config_dir
from .domain.timeouts import CODEX_IPC_TIMEOUTS

MAX_MESSAGE = 65536
PROTOCOL_VERSION = 2


def status_revision_metadata(*, root=None, snapshot=None) -> dict[str, object]:
    """Return compact protocol and monotonic store revision metadata for IPC status."""
    from .storage.revisions import current_revisions

    revs = snapshot if snapshot is not None else current_revisions(root)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "settings_revision": revs.config,
        "revisions": revs.to_dict(),
    }


def prompt_digest(text):
    """Return a compact, deterministic fingerprint for prompt text in IPC status.

    Preserves None (inherited default) and "" (empty draft) as distinct values
    so callers can distinguish inheritance, blank drafts, and whitespace edits
    without echoing full prompt bodies over the 64 KiB control socket.
    """
    if text is None:
        return None
    if text == "":
        return ""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f"sha256:{digest}:{len(text)}"


def watch_settings(config):
    targets = config.monitored_targets()
    providers = {target.provider for target in targets}
    return {"targets": [list(row) for row in sorted((t.key, *t.signal_actions()) for t in targets)],
            "recipient_policies": [[t.key, prompt_digest(t.custom_prompt), t.prompt_limit, t.goal_limit, t.custom_prompt_once] for t in sorted(targets, key=lambda t: t.key)],
            "signal": prompt_digest(config.continue_prompt), "goal": config.goal_mode,
            "grace": config.grace_seconds, "poll": config.poll_seconds,
            "codex_path": config.codex_path, "prompt_limit": config.prompt_limit, "goal_limit": config.goal_limit,
            "provider": next(iter(providers)) if len(providers) == 1 else "all",
            "provider_paths": {p: getattr(config, p + "_path") for p in sorted(providers)},
            "global_paused": bool(getattr(config, "global_paused", False)),
            "paused_providers": list(getattr(config, "paused_providers", ()) or ()),
    }


def watch_restart_settings(settings):
    """Worker identity excludes messages, which are read at delivery time.

    Keep one projection for controller and UI: treating a saved draft as a
    worker change makes typing stop quota checks or falsely show Reloading.
    Per-target limits and action/routing settings still require a restart.
    """
    excluded = {"signal", "global_paused", "paused_providers"}
    result = {key: value for key, value in (settings or {}).items() if key not in excluded}
    if "recipient_policies" in result:
        result["recipient_policies"] = [[row[0], row[2], row[3]] for row in result["recipient_policies"]]
    return result


def control_path():
    return config_dir() / "tray-control.sock"


def request(command="status", *, timeout=CODEX_IPC_TIMEOUTS.shutdown, **payload):
    path = control_path()
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError("Tray control endpoint is not a socket owned by this user")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        body = {"command": command, **payload}
        connection.sendall(json.dumps(body).encode() + b"\n")
        stream = connection.makefile("rb")
        try:
            line = stream.readline(MAX_MESSAGE + 1)
        finally:
            stream.close()
        if not line.endswith(b"\n") or len(line) > MAX_MESSAGE:
            raise RuntimeError("Invalid tray control response")
        response = json.loads(line)
        if response.get("error"):
            raise RuntimeError(response["error"])
        return response["status"]


class ControlServer:
    def __init__(self, handler):
        self.handler = handler
        self.server = None
        self.thread = None

    def start(self):
        path = control_path()
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError("Refusing to replace an unrelated tray control file")
            try:
                request(timeout=1)
            except (OSError, RuntimeError):
                # Only remove an endpoint proven stale, never a live busy server.
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(1)
                    try:
                        probe.connect(str(path))
                    except ConnectionRefusedError:
                        path.unlink()
                    else:
                        raise RuntimeError("Another tray is already running")
            else:
                raise RuntimeError("Another tray is already running")
        handler = self.handler
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                if hasattr(socket, "SO_PEERCRED"):
                    _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    if uid != os.getuid():
                        return
                try:
                    line = self.rfile.readline(MAX_MESSAGE + 1)
                    if len(line) > MAX_MESSAGE or not line.endswith(b"\n"):
                        raise ValueError("Invalid tray control request")
                    data = json.loads(line)
                    command = data["command"]
                    extra = {key: value for key, value in data.items() if key != "command"}
                    response = {"status": handler(command, **extra) if extra else handler(command)}
                except Exception as exc:
                    response = {"error": str(exc)}
                try:
                    self.wfile.write(json.dumps(response).encode() + b"\n")
                except OSError:
                    pass
        self.server = socketserver.UnixStreamServer(str(path), Handler)
        path.chmod(0o600)
        self.inode = path.stat().st_ino
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
        self.thread.start()

    def close(self):
        if self.server is None:
            return
        self.server.shutdown()
        self.server.server_close()
        path = control_path()
        try:
            if path.lstat().st_ino == self.inode:
                path.unlink()
        except FileNotFoundError:
            pass
