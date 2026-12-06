"""Wrapped terminals get rows and columns in the right order without a real terminal."""
from __future__ import annotations

import os
import shutil
import signal

import pytest

from recharge_ai_task import wrapper
from recharge_ai_task.wrapper import WrapperConfig, run_wrapper


class ExitedPty:
    def read(self, size):
        return ""

    def write(self, data):
        pass

    def isalive(self):
        return False

    @property
    def exitstatus(self):
        return 0


def _fallback_terminal(monkeypatch):
    # shutil returns its fallback when stdout is not a terminal.
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback: os.terminal_size(fallback))


def test_wrapper_starts_a_120_by_24_terminal_without_a_real_one(monkeypatch):
    dimensions = []
    monkeypatch.setattr(wrapper, "spawn_pty", lambda argv, dims: dimensions.append(dims) or ExitedPty())
    monkeypatch.setattr(wrapper, "forward_stdin", lambda *args: None)
    monkeypatch.setattr(wrapper, "discover_codex", lambda explicit=None: "codex")
    _fallback_terminal(monkeypatch)
    assert run_wrapper(WrapperConfig()) == 0
    assert dimensions == [(24, 120)]  # (rows, columns), not a 24-column terminal


@pytest.mark.skipif(not hasattr(signal, "SIGWINCH"), reason="POSIX terminal resize signal")
def test_resize_handler_uses_the_same_fallback_order(monkeypatch):
    from recharge_ai_task import pty_unix

    class Session:
        size = None

        def resize(self, rows, cols):
            self.size = (rows, cols)

    session = Session()
    _fallback_terminal(monkeypatch)
    restore = pty_unix.install_resize_handler(session)
    try:
        signal.getsignal(signal.SIGWINCH)(signal.SIGWINCH, None)
    finally:
        restore()
    assert session.size == (24, 120)
