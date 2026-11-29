"""Start a missing Codex desktop router for the selected profile."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import threading
import time
from urllib.parse import quote

from .codex_ipc import DesktopIPC
from .config import AppConfig

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}
_LAST_OPEN: dict[str, float] = {}
_OPEN_COOLDOWN = 30.0


def _probe(endpoint: str, timeout: float) -> bool:
    try:
        with DesktopIPC(endpoint, timeout=timeout):
            return True
    except RuntimeError as exc:
        # DesktopIPC wraps initialization failures; only a missing or refused
        # socket is evidence that starting the app might help.
        if isinstance(exc.__cause__, (FileNotFoundError, ConnectionRefusedError)):
            return False
        raise


def ensure_router(target, *, timeout=20) -> str:
    """Return the verified profile endpoint, optionally starting its app.

    Initialization checks socket ownership and protocol readiness. No chat
    request is sent. A successful URL dispatch alone does not prove readiness.
    """
    if target.kind != "thread" or target.provider != "codex" or not target.id:
        raise ValueError("A Codex thread is required to start the desktop router")
    if not target.instance or not Path(target.instance).is_absolute():
        raise ValueError("The selected Codex profile must have an absolute path")
    endpoint = str(Path(target.instance) / "ipc" / "ipc.sock")
    if target.endpoint and target.endpoint != endpoint:
        raise ValueError("The selected Codex endpoint does not match its profile; refresh chats and retry")
    if timeout <= 0:
        raise TimeoutError("Timed out before checking the Codex desktop router")
    deadline = time.monotonic() + timeout
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(target.instance, threading.Lock())
    if not lock.acquire(timeout=max(0, deadline - time.monotonic())):
        raise TimeoutError("Timed out waiting for another Codex desktop startup attempt")
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out before checking the Codex desktop router")
        if _probe(endpoint, min(2, remaining)):
            return endpoint
        if not AppConfig.load().launch_codex_desktop:
            raise RuntimeError("Codex desktop is not reachable and automatic launch is disabled. Enable it in settings or open Codex for this profile, then retry.")
        now = time.monotonic()
        if now - _LAST_OPEN.get(target.instance, float('-inf')) >= _OPEN_COOLDOWN:
            remaining = deadline - now
            if remaining <= 0:
                raise TimeoutError("Timed out before launching Codex desktop")
            env = dict(os.environ, CODEX_HOME=target.instance)
            url = "codex://threads/" + quote(target.id, safe="")
            _LAST_OPEN[target.instance] = now
            try:
                result = subprocess.run(["xdg-open", url], env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        timeout=min(5, remaining), check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError("Could not dispatch the Codex desktop link. Check that a Codex URL handler is registered, then open Codex for this profile and retry.") from exc
            if result.returncode:
                raise RuntimeError("Could not dispatch the Codex desktop link. Check that a Codex URL handler is registered, then open Codex for this profile and retry.")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex desktop did not expose the selected profile's router in time. Check the URL handler and profile, then retry; desktop accessibility is a separate requirement for Goal controls.")
            time.sleep(min(.2, remaining))
            remaining = deadline - time.monotonic()
            if remaining > 0 and _probe(endpoint, min(2, remaining)):
                return endpoint
    finally:
        lock.release()
