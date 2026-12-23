"""Cross-platform PTY factory."""

from __future__ import annotations

import sys
import threading
from typing import Protocol


class StopEvent:
    def __init__(self) -> None:
        self._flag = threading.Event()
        self._wakeup = threading.Event()

    def set(self) -> None:
        self._flag.set()
        self._wakeup.set()

    def is_set(self) -> bool:
        return self._flag.is_set()

    def wake(self) -> None:
        """Interrupt a wait to recheck state without stopping the worker."""
        self._wakeup.set()

    def wait_woken(self, timeout: float) -> bool:
        woken = self._wakeup.wait(timeout)
        self._wakeup.clear()
        return woken

    def wait(self, timeout: float) -> bool:
        if not self._flag.is_set():
            self.wait_woken(timeout)
        return self._flag.is_set()


class PtySession(Protocol):
    def read(self, size: int) -> str: ...
    def write(self, data: str) -> None: ...
    def isalive(self) -> bool: ...
    @property
    def exitstatus(self) -> int | None: ...


def spawn_pty(argv: list[str], dimensions: tuple[int, int]) -> PtySession:
    if sys.platform == "win32":
        from .pty_win import spawn_pty as _spawn

        return _spawn(argv, dimensions)
    from .pty_unix import spawn_pty as _spawn

    return _spawn(argv, dimensions)


def forward_stdin(pty: PtySession, stop: StopEvent) -> None:
    if sys.platform == "win32":
        from .pty_win import forward_stdin as _forward
    else:
        from .pty_unix import forward_stdin as _forward
    _forward(pty, stop)


def sleep_with_proxy(
    pty: PtySession,
    stop: StopEvent,
    wake_at: int,
    user_input: threading.Event | None = None,
) -> bool:
    if sys.platform == "win32":
        from .pty_win import sleep_with_proxy as _sleep
    else:
        from .pty_unix import sleep_with_proxy as _sleep
    return _sleep(pty, stop, wake_at, user_input)
