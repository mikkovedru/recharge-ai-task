"""Wrapped terminals stay usable when a limit message has no readable reset time."""
from __future__ import annotations

import threading
import time

import pytest

from recharge_ai_task import wrapper
from recharge_ai_task.parser import LimitWatcher
from recharge_ai_task.wrapper import WrapperConfig, run_wrapper


class ScriptedPty:
    """Emit chunks in order, record writes and exit after the first submission."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._alive = True
        self.written = []
        self._lock = threading.Lock()

    def read(self, size):
        with self._lock:
            if self._chunks:
                return self._chunks.pop(0)
        time.sleep(0.02)
        return ""

    def write(self, data):
        self.written.append(data)
        if data in ("\n", "\r"):
            with self._lock:
                self._alive = False

    def isalive(self):
        with self._lock:
            return self._alive

    def stop(self):
        with self._lock:
            self._alive = False

    @property
    def exitstatus(self):
        return 0


def _patch_wrapper(monkeypatch, fake):
    monkeypatch.setattr(wrapper, "spawn_pty", lambda argv, dims: fake)
    monkeypatch.setattr(wrapper, "sleep_with_proxy", lambda *args: True)
    monkeypatch.setattr(wrapper, "forward_stdin", lambda *args: None)
    monkeypatch.setattr(wrapper, "discover_codex", lambda explicit=None: "codex")


def _run_with_deadline(config, fake, seconds=5):
    result = {}
    thread = threading.Thread(target=lambda: result.setdefault("code", run_wrapper(config)), daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        fake.stop()
        thread.join(2)
        pytest.fail("The wrapper stopped proxying output and never finished")
    return result["code"]


@pytest.mark.parametrize("text", [
    "stream error: rate limit exceeded, try again in a moment.\n",
    "You've hit your usage limit. Try again at your convenience.\n",
])
def test_unreadable_reset_wording_is_not_a_timer(text):
    assert LimitWatcher().feed(text) is None


def test_unreadable_clock_falls_back_to_a_readable_duration():
    result = LimitWatcher().feed("Usage limit. Try again at your convenience, or try again in 2 minutes.\n")
    assert result is not None
    assert result[1] == "2 minutes"
    assert abs(result[0] - (time.time() + 120)) <= 2


def test_unreadable_limit_message_keeps_proxying_and_later_limit_continues(monkeypatch, capsys):
    fake = ScriptedPty([
        "stream error: rate limit exceeded, try again in a moment.\n",
        "visible after the odd message\n",
        "You've hit your usage limit. Try again in 1 second.\n",
    ])
    _patch_wrapper(monkeypatch, fake)
    code = _run_with_deadline(WrapperConfig(grace_seconds=0, key_delay=0.01), fake)
    assert code == 0
    assert "visible after the odd message" in capsys.readouterr().out
    assert "Continue" in "".join(fake.written)


def test_limit_handling_failure_keeps_the_output_proxy_alive(monkeypatch, capsys):
    class FailingWatcher(LimitWatcher):
        def feed(self, chunk):
            if "boom" in chunk:
                raise RuntimeError("unexpected watcher failure")
            return None

    fake = ScriptedPty(["boom\n", "still visible\n"])
    _patch_wrapper(monkeypatch, fake)
    monkeypatch.setattr(wrapper, "LimitWatcher", FailingWatcher)
    threading.Timer(1.0, fake.stop).start()
    assert _run_with_deadline(WrapperConfig(key_delay=0.01), fake) == 0
    captured = capsys.readouterr()
    assert "still visible" in captured.out
    assert "Limit handling failed" in captured.err
