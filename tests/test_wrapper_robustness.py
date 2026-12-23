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


class _AlivePty:
    """Stay alive across writes until explicitly stopped."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._alive = True
        self.written = []
        self._lock = threading.Lock()

    def push(self, chunk):
        with self._lock:
            self._chunks.append(chunk)

    def read(self, size):
        with self._lock:
            if self._chunks:
                return self._chunks.pop(0)
        time.sleep(0.02)
        return ""

    def write(self, data):
        with self._lock:
            self.written.append(data)

    def isalive(self):
        with self._lock:
            return self._alive

    def stop(self):
        with self._lock:
            self._alive = False

    @property
    def exitstatus(self):
        return 0


def test_wait_for_quota_recovery_cancels_on_user_input(monkeypatch):
    from recharge_ai_task import quota
    from recharge_ai_task.pty_backend import StopEvent

    ready_quota = quota.parse_quota({
        "primary": {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": int(time.time()) + 300},
        "credits": {"hasCredits": False, "unlimited": False},
        "rateLimitReachedType": None,
    })

    # Cancel during fetch_quota: must return None without sleeping.
    sleep_calls = []
    event = threading.Event()
    monkeypatch.setattr(wrapper, "sleep_with_proxy", lambda *args: sleep_calls.append(args) or True)

    def fetch_and_cancel(_codex):
        event.set()
        return ready_quota

    monkeypatch.setattr(wrapper, "fetch_quota", fetch_and_cancel)
    pty = _AlivePty([])
    assert wrapper.wait_for_quota_recovery(
        pty, StopEvent(), "codex", time.time() + 120, 60, initial=None, poll_seconds=30, user_input=event
    ) is None
    assert sleep_calls == []

    # Cancel during fetch_quota error path even past fallback_at.
    event = threading.Event()

    def fetch_fail_and_cancel(_codex):
        event.set()
        raise RuntimeError("quota unavailable")

    monkeypatch.setattr(wrapper, "fetch_quota", fetch_fail_and_cancel)
    assert wrapper.wait_for_quota_recovery(
        pty, StopEvent(), "codex", time.time() - 10, 60, initial=None, poll_seconds=30, user_input=event
    ) is None

    # Cancel promptly during the grace sleep using the real sleep_with_proxy.
    from recharge_ai_task.pty_backend import sleep_with_proxy as real_sleep

    monkeypatch.setattr(wrapper, "sleep_with_proxy", real_sleep)
    monkeypatch.setattr(wrapper, "fetch_quota", lambda _codex: ready_quota)
    stop = StopEvent()
    event = threading.Event()
    result = {}

    def _run():
        result["value"] = wrapper.wait_for_quota_recovery(
            pty, stop, "codex", time.time() + 120, 60, initial=ready_quota, poll_seconds=30, user_input=event
        )

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    time.sleep(0.05)
    started = time.monotonic()
    event.set()
    stop.wake()
    thread.join(timeout=1.5)
    elapsed = time.monotonic() - started
    assert not thread.is_alive(), "wait_for_quota_recovery did not cancel promptly on user input"
    assert elapsed < 1.0
    assert result["value"] is None
    assert not stop.is_set()


def test_codex_wrapper_cancels_pending_recovery_on_manual_input(monkeypatch, capsys):
    from recharge_ai_task import quota

    ready_quota = quota.parse_quota({
        "primary": {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": int(time.time()) + 300},
        "credits": {"hasCredits": False, "unlimited": False},
        "rateLimitReachedType": None,
    })
    fake = _AlivePty(["You've hit your usage limit. Try again in 30 seconds.\n"])
    captured = {}
    stdin_ready = threading.Event()
    fetch_calls = []
    second_fetch = threading.Event()

    def capture_stdin(stdin_pty, stop):
        captured["stdin_pty"] = stdin_pty
        captured["stop"] = stop
        stdin_ready.set()

    def fake_fetch(_codex):
        fetch_calls.append(time.monotonic())
        if len(fetch_calls) >= 2:
            second_fetch.set()
        return ready_quota

    sleep_entered = threading.Event()
    from recharge_ai_task.pty_backend import sleep_with_proxy as real_sleep

    def tracked_sleep(pty, stop, wake_at, user_input=None):
        sleep_entered.set()
        return real_sleep(pty, stop, wake_at, user_input)

    monkeypatch.setattr(wrapper, "spawn_pty", lambda argv, dims: fake)
    monkeypatch.setattr(wrapper, "forward_stdin", capture_stdin)
    monkeypatch.setattr(wrapper, "discover_codex", lambda explicit=None: "codex")
    monkeypatch.setattr(wrapper, "looks_like_codex_cli", lambda _path: True)
    monkeypatch.setattr(wrapper, "fetch_quota", fake_fetch)
    monkeypatch.setattr(wrapper, "sleep_with_proxy", tracked_sleep)

    thread = threading.Thread(
        target=lambda: captured.setdefault("code", run_wrapper(
            WrapperConfig(provider="codex", grace_seconds=30, poll_seconds=30, key_delay=0.01)
        )),
        daemon=True,
    )
    thread.start()
    try:
        assert stdin_ready.wait(2.0)
        assert sleep_entered.wait(2.0)
        assert captured["stdin_pty"] is not fake

        captured["stdin_pty"].write("manual input\n")
        time.sleep(0.25)

        assert fake.isalive()
        assert not captured["stop"].is_set()
        assert "".join(fake.written) == "manual input\n"
        assert "Continue" not in "".join(fake.written)
        assert "/goal resume" not in "".join(fake.written)

        # Verify recovery state reset cleanly by triggering a second limit.
        fake.push("You've hit your usage limit. Try again in 30 seconds.\n")
        assert second_fetch.wait(2.0), "waiting_for_reset was not cleared after cancellation"
        assert fake.isalive()
        assert not captured["stop"].is_set()
        captured["stdin_pty"].write("x")
        time.sleep(0.15)
    finally:
        fake.stop()
        thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert captured["code"] == 0
    assert "Continue" not in "".join(fake.written)
    err = capsys.readouterr().err
    assert "Manual terminal input cancelled" in err
    assert "exited before" not in err.lower()


def test_codex_wrapper_cancels_fallback_sleep_on_manual_input(monkeypatch, capsys):
    fake = _AlivePty(["You've hit your usage limit. Try again in 30 seconds.\n"])
    captured = {}
    stdin_ready = threading.Event()
    sleep_entered = threading.Event()
    sleep_returned = threading.Event()
    from recharge_ai_task.pty_backend import sleep_with_proxy as real_sleep

    def capture_stdin(stdin_pty, stop):
        captured["stdin_pty"] = stdin_pty
        captured["stop"] = stop
        stdin_ready.set()

    def tracked_sleep(pty, stop, wake_at, user_input=None):
        sleep_entered.set()
        try:
            return real_sleep(pty, stop, wake_at, user_input)
        finally:
            sleep_returned.set()

    monkeypatch.setattr(wrapper, "spawn_pty", lambda argv, dims: fake)
    monkeypatch.setattr(wrapper, "forward_stdin", capture_stdin)
    monkeypatch.setattr(wrapper, "discover_codex", lambda explicit=None: "codex")
    monkeypatch.setattr(wrapper, "looks_like_codex_cli", lambda _path: False)
    monkeypatch.setattr(wrapper, "sleep_with_proxy", tracked_sleep)

    thread = threading.Thread(
        target=lambda: captured.setdefault("code", run_wrapper(
            WrapperConfig(provider="codex", grace_seconds=30, poll_seconds=30, key_delay=0.01)
        )),
        daemon=True,
    )
    thread.start()
    try:
        assert stdin_ready.wait(2.0)
        assert sleep_entered.wait(2.0)
        assert captured["stdin_pty"] is not fake

        captured["stdin_pty"].write("hi\r")
        assert sleep_returned.wait(1.0), "fallback sleep_with_proxy did not cancel promptly on user input"
        time.sleep(0.15)
        assert fake.isalive()
        assert not captured["stop"].is_set()
        assert "".join(fake.written) == "hi\r"
        assert "Continue" not in "".join(fake.written)
    finally:
        fake.stop()
        thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert captured["code"] == 0
    err = capsys.readouterr().err
    assert "Manual terminal input cancelled" in err
    assert "exited before" not in err.lower()
