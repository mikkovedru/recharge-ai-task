"""Unit tests for typed execution errors and tightened exception boundaries."""
from __future__ import annotations

from dataclasses import replace

import pytest

from recharge_ai_task import codex_ipc, followup_queue, session_delivery, target_delivery, watch
from recharge_ai_task.config import AppConfig
from recharge_ai_task.domain import (
    DefinitiveRejection,
    DeliveryOutcome,
    DeliveryUncertain,
    ProfileMismatch,
    ProviderUnavailable,
    RechargeError,
    SessionBusy,
    UnsupportedCapability,
    classify_execution_error,
)
from recharge_ai_task.quota import Quota, RateWindow
from recharge_ai_task.targets import Target


def _codex_target(tmp_path, *, send_prompt=True, send_goal=False):
    ipc = tmp_path / "ipc" / "ipc.sock"
    ipc.parent.mkdir(parents=True, exist_ok=True)
    ipc.touch()
    return Target(
        "thread",
        "thread-1",
        "Demo",
        instance=str(tmp_path),
        endpoint=str(ipc),
        desktop_available=True,
        task_status="Idle",
        goal_status="No goal",
        send_prompt=send_prompt,
        send_goal=send_goal,
    )


def test_error_hierarchy_and_delivery_uncertain_identity():
    assert codex_ipc.DeliveryUncertain is DeliveryUncertain
    for cls in (
        ProviderUnavailable,
        ProfileMismatch,
        SessionBusy,
        DefinitiveRejection,
        DeliveryUncertain,
        UnsupportedCapability,
    ):
        assert issubclass(cls, RechargeError)
        assert issubclass(cls, RuntimeError)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ProviderUnavailable("down"), DeliveryOutcome.TEMPORARILY_WITHHELD),
        (ProviderUnavailable("broken", retryable=False), DeliveryOutcome.PERMANENTLY_REJECTED),
        (SessionBusy("busy"), DeliveryOutcome.TEMPORARILY_WITHHELD),
        (ProfileMismatch("wrong profile"), DeliveryOutcome.PERMANENTLY_REJECTED),
        (DefinitiveRejection("bad session"), DeliveryOutcome.PERMANENTLY_REJECTED),
        (DefinitiveRejection("empty", retryable=True), DeliveryOutcome.TEMPORARILY_WITHHELD),
        (DeliveryUncertain("maybe sent"), DeliveryOutcome.UNCERTAIN),
        (DeliveryUncertain("maybe sent", retryable=True), DeliveryOutcome.UNCERTAIN),
        (UnsupportedCapability("no goal"), DeliveryOutcome.PERMANENTLY_REJECTED),
        (RuntimeError("generic"), DeliveryOutcome.TEMPORARILY_WITHHELD),
    ],
)
def test_classify_execution_error(exc, expected):
    assert classify_execution_error(exc) is expected


@pytest.mark.parametrize(
    ("exc", "expected_outcome"),
    [
        (ProviderUnavailable("socket down"), DeliveryOutcome.TEMPORARILY_WITHHELD),
        (SessionBusy("focus lost"), DeliveryOutcome.TEMPORARILY_WITHHELD),
        (ProfileMismatch("wrong profile"), DeliveryOutcome.PERMANENTLY_REJECTED),
        (DefinitiveRejection("rejected"), DeliveryOutcome.PERMANENTLY_REJECTED),
        (DeliveryUncertain("unconfirmed"), DeliveryOutcome.UNCERTAIN),
        (UnsupportedCapability("unsupported"), DeliveryOutcome.PERMANENTLY_REJECTED),
    ],
)
def test_deliver_targets_maps_typed_errors(monkeypatch, tmp_path, exc, expected_outcome):
    target = _codex_target(tmp_path)

    def fail(*_a, **_kw):
        raise exc

    monkeypatch.setattr(target_delivery, "_send_thread", fail)
    result, = target_delivery.deliver_targets([target], "Continue")
    assert result.outcome is expected_outcome
    assert result.uncertain is (expected_outcome is DeliveryOutcome.UNCERTAIN)
    assert result.retryable is (expected_outcome is DeliveryOutcome.TEMPORARILY_WITHHELD)


def test_send_thread_and_recover_target_raise_and_classify_typed_errors(tmp_path):
    claude_target = Target("thread", "t1", "Claude", provider="claude")
    with pytest.raises(UnsupportedCapability):
        target_delivery._send_thread(claude_target, "Continue")

    other_ipc = tmp_path / "other" / "ipc" / "ipc.sock"
    other_ipc.parent.mkdir(parents=True)
    other_ipc.touch()
    mismatched = Target(
        "thread", "t1", "Codex",
        instance=str(tmp_path / "expected"),
        endpoint=str(other_ipc),
        desktop_available=True,
    )
    mismatch_res = target_delivery.recover_target(mismatched, "Continue")
    assert mismatch_res.outcome is DeliveryOutcome.PERMANENTLY_REJECTED
    assert mismatch_res.retryable is False

    empty_res = target_delivery.recover_target(_codex_target(tmp_path), "   ")
    assert empty_res.outcome is DeliveryOutcome.TEMPORARILY_WITHHELD
    assert empty_res.retryable is True

    unsupported_kind = Target("bogus", "x1", "Bad", provider="codex")
    kind_res, = target_delivery.deliver_targets([unsupported_kind], "Continue")
    assert kind_res.outcome is DeliveryOutcome.PERMANENTLY_REJECTED


def test_session_delivery_raises_typed_errors_for_missing_cwd_and_busy(monkeypatch, tmp_path):
    missing = str(tmp_path / "does-not-exist")
    opencode_missing = Target("session", "oc-1", "OC", provider="opencode", cwd=missing, instance=str(tmp_path), endpoint=str(tmp_path / "opencode.db"))
    with pytest.raises(DefinitiveRejection):
        session_delivery._continue_opencode(opencode_missing, "Continue")

    gemini_missing = Target("session", "gm-1", "GM", provider="gemini", cwd=missing, instance=str(tmp_path), endpoint=str(tmp_path / "chat.jsonl"))
    with pytest.raises(DefinitiveRejection):
        session_delivery._continue_gemini(gemini_missing, "Continue")

    monkeypatch.setattr(session_delivery, "active_session", lambda _target: True)
    opencode_busy = replace(opencode_missing, cwd=str(tmp_path))
    with pytest.raises(SessionBusy):
        session_delivery._continue_opencode(opencode_busy, "Continue")

    gemini_busy = replace(gemini_missing, cwd=str(tmp_path))
    with pytest.raises(SessionBusy):
        session_delivery._continue_gemini(gemini_busy, "Continue")


def test_followup_queue_handles_unsupported_uncertain_and_rejected_errors(monkeypatch, tmp_path):
    from recharge_ai_task import goal_control

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    target = _codex_target(tmp_path)
    monkeypatch.setattr(followup_queue, "_codex_live_state", lambda _t: {"task": {"type": "active"}, "goal": None})

    class FakeGoals:
        def __init__(self, exc):
            self._exc = exc
            self.server = self

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def call(self, *_a):
            raise self._exc

    item = followup_queue.add_followup(target, kind="message", text="First", trigger="after_turn")
    monkeypatch.setattr(goal_control, "NativeGoals", lambda *_a, **_kw: FakeGoals(UnsupportedCapability("no queue")))
    fallback = followup_queue.push_codex_native_queue(target, item)
    assert fallback.status == "fallback"
    assert fallback.item.delivery_mode == "watched"

    item2 = followup_queue.add_followup(target, kind="message", text="Second", trigger="after_turn")
    monkeypatch.setattr(goal_control, "NativeGoals", lambda *_a, **_kw: FakeGoals(DeliveryUncertain("dropped")))
    uncertain = followup_queue.push_codex_native_queue(target, item2)
    assert uncertain.status == "uncertain"
    assert uncertain.item.status == "uncertain"

    item3 = followup_queue.add_followup(target, kind="message", text="Third", trigger="after_turn")
    monkeypatch.setattr(goal_control, "NativeGoals", lambda *_a, **_kw: FakeGoals(DefinitiveRejection("invalid thread")))
    failed = followup_queue.push_codex_native_queue(target, item3)
    assert failed.status == "failed"
    assert failed.item.status == "failed"


def test_watch_never_turns_delivery_uncertain_into_retryable(monkeypatch, tmp_path):
    target = _codex_target(tmp_path)
    monkeypatch.setattr(watch, "discover_codex", lambda *_: "codex")
    monkeypatch.setattr(
        watch,
        "fetch_quota",
        lambda *a, **kw: Quota("plus", RateWindow(0, 300, 10000), RateWindow(0, 10080, 10000), False),
    )
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda *a, **kw: True)
    monkeypatch.setattr("recharge_ai_task.delivery_status.append_status", lambda d, _t: d)
    monkeypatch.setattr("recharge_ai_task.activity.record", lambda *a, **kw: None)

    def run_raising(exc):
        stop = watch.StopEvent()
        state = watch.WatchState(pending=True, wake_at=0, recovered_at=0, startup_checked=True)

        def boom(*_a, **_kw):
            raise exc

        monkeypatch.setattr(watch, "send_signals", boom)
        monkeypatch.setattr(stop, "wait", lambda *_a, **_kw: stop.set())
        watch.run_desktop_watch(
            watch.WatchConfig(desktop_targets=(target,), state=state, poll_seconds=1, grace_seconds=0),
            stop,
        )
        return state

    uncertain_state = run_raising(DeliveryUncertain("may have sent"))
    assert target.key in uncertain_state.delivered
    assert uncertain_state.pending is False

    mismatch_state = run_raising(ProfileMismatch("wrong profile"))
    assert target.key in mismatch_state.delivered
    assert mismatch_state.pending is False

    busy_state = run_raising(SessionBusy("locked"))
    assert target.key not in busy_state.delivered
    assert busy_state.pending is True
