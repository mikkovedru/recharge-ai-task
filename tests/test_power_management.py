"""Tests for power management integration (Review item 8.5)."""

from __future__ import annotations

from pathlib import Path
import stat
import sys

import pytest

from recharge_ai_task import followup_queue, power, quota, watch
from recharge_ai_task.config import AppConfig
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.power import (
    ClockDriftMonitor,
    NetworkMonitor,
    PowerPolicy,
    PowerStatus,
    SuspendInhibitor,
    evaluate_power_policy,
    install_shutdown_handlers,
    utc_iso,
)
from recharge_ai_task.pty_backend import StopEvent
from recharge_ai_task.scheduler import BlockReason, ExecutionContext, evaluate_execution_gate
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target


def _target(tid: str = "p-1") -> Target:
    return Target(
        kind="thread",
        id=tid,
        title=f"Chat {tid}",
        provider="codex",
        cwd="/tmp/repo",
        endpoint=f"/tmp/{tid}.jsonl",
        send_prompt=True,
        send_goal=False,
    )


def test_power_policy_validation_and_app_config_roundtrip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    assert PowerPolicy().is_default is True

    policy = PowerPolicy(
        pause_on_battery=True,
        min_battery_percent=20,
        inhibit_suspend_during_delivery=True,
        clock_jump_threshold_seconds=45.0,
        require_network=True,
    )
    assert policy.is_default is False
    AppConfig(power_policy=policy.to_dict()).save()
    loaded = AppConfig.load().effective_power_policy()
    assert loaded == policy

    with pytest.raises(ValueError, match="min_battery_percent"):
        PowerPolicy(min_battery_percent=101)
    with pytest.raises(ValueError, match="clock_jump_threshold_seconds"):
        PowerPolicy(clock_jump_threshold_seconds=0.0)
    with pytest.raises(ValueError, match="pause_on_battery"):
        PowerPolicy(pause_on_battery="yes")  # type: ignore[arg-type]


def test_battery_and_network_policy_evaluation() -> None:
    pause_policy = PowerPolicy(pause_on_battery=True)
    assert evaluate_power_policy(pause_policy, PowerStatus(on_battery=True, battery_percent=80.0))[0] is False
    assert evaluate_power_policy(pause_policy, PowerStatus(on_battery=False, battery_percent=80.0))[0] is True
    # Desktop/server with unknown battery fails open cleanly.
    assert evaluate_power_policy(pause_policy, PowerStatus(on_battery=None, battery_percent=None))[0] is True

    min_policy = PowerPolicy(min_battery_percent=20)
    assert evaluate_power_policy(min_policy, PowerStatus(on_battery=True, battery_percent=15.0))[0] is False
    assert evaluate_power_policy(min_policy, PowerStatus(on_battery=True, battery_percent=20.0))[0] is False
    assert evaluate_power_policy(min_policy, PowerStatus(on_battery=True, battery_percent=21.0))[0] is True
    assert evaluate_power_policy(min_policy, PowerStatus(on_battery=False, battery_percent=10.0))[0] is True

    net_policy = PowerPolicy(require_network=True)
    assert evaluate_power_policy(net_policy, PowerStatus(network_online=False))[0] is False
    assert evaluate_power_policy(net_policy, PowerStatus(network_online=True))[0] is True
    assert evaluate_power_policy(net_policy, PowerStatus(network_online=None))[0] is True


def test_clock_drift_monitor_detects_ntp_shift_and_suspend_resume() -> None:
    wall = [1_000.0]
    mono = [500.0]
    monitor = ClockDriftMonitor(
        threshold_seconds=30.0,
        wall_clock=lambda: wall[0],
        monotonic_clock=lambda: mono[0],
    )
    assert utc_iso(1_000.0).endswith("+00:00")

    # Normal 10s tick: no event.
    wall[0] += 10.0
    mono[0] += 10.0
    assert monitor.check(expected_interval=10.0) is None

    # NTP backward/forward shift without expected_interval gap.
    wall[0] += 120.0
    mono[0] += 1.0
    shift = monitor.check()
    assert shift is not None and shift.kind == "wall_clock_shift"
    assert shift.detected_at_utc.endswith("+00:00")

    # Suspend/resume leap where wall and monotonic jump far beyond expected_interval.
    wall[0] += 300.0
    mono[0] += 300.0
    resume = monitor.check(expected_interval=30.0)
    assert resume is not None and resume.kind == "suspend_resume"

    # Remaining wait recalculates directly against UTC epoch deadline.
    deadline = wall[0] + 60.0
    assert monitor.remaining_seconds(deadline) == 60.0
    wall[0] += 40.0
    assert monitor.remaining_seconds(deadline) == 20.0
    wall[0] += 50.0
    assert monitor.remaining_seconds(deadline) == 0.0


def test_network_monitor_detects_reconnection_transition() -> None:
    states = iter([True, False, False, True, True])
    monitor = NetworkMonitor(probe=lambda: next(states))
    assert monitor.check_reconnected() is False  # initial True
    assert monitor.check_reconnected() is False  # True -> False
    assert monitor.check_reconnected() is False  # False -> False
    assert monitor.check_reconnected() is True   # False -> True
    assert monitor.check_reconnected() is False  # True -> True


def test_suspend_inhibitor_lifecycle_and_graceful_fallback(tmp_path: Path, monkeypatch) -> None:
    # Disabled is a no-op.
    with SuspendInhibitor(enabled=False) as inh:
        assert inh.active is False

    if sys.platform != "linux":
        return

    # Missing binary degrades softly without raising.
    monkeypatch.setattr(power.shutil, "which", lambda _name: None)
    with SuspendInhibitor(enabled=True) as inh:
        assert inh.active is False

    # Fake systemd-inhibit executable verifies spawn and clean teardown.
    marker = tmp_path / "args.txt"
    fake = tmp_path / "systemd-inhibit"
    fake.write_text(
        f"#!/bin/sh\necho \"$@\" > {str(marker)!r}\nexec sleep 30\n",
        encoding="utf-8",
    )
    fake.chmod(stat.S_IRWXU)
    monkeypatch.setattr(power.shutil, "which", lambda name: str(fake) if name == "systemd-inhibit" else None)

    with SuspendInhibitor(enabled=True, reason="Test delivery") as inh:
        assert inh.active is True
        import time as _time
        deadline = _time.monotonic() + 2.0
        while not marker.exists() and _time.monotonic() < deadline:
            _time.sleep(0.01)
    assert inh.active is False
    args_text = marker.read_text(encoding="utf-8")
    assert "--what=sleep" in args_text
    assert "--who=recharge-ai-task" in args_text


def test_execution_gate_and_watch_power_integration(monkeypatch) -> None:
    target = _target("pw-1")
    auto_gate = evaluate_execution_gate(
        ExecutionContext(target=target, power_blocked_detail="Paused on battery.")
    )
    assert auto_gate.allowed is False
    assert auto_gate.primary_reason is BlockReason.POWER_POLICY
    manual_gate = evaluate_execution_gate(
        ExecutionContext(target=target, manual=True, power_blocked_detail="Paused on battery.")
    )
    assert manual_gate.allowed is True

    # Battery policy withholds automatic delivery while checkpointing on graceful stop.
    monkeypatch.setattr(watch, "discover_codex", lambda _path: "codex")
    monkeypatch.setattr(watch, "quota_stopped_targets", lambda *_a, **_kw: (set(), []))
    monkeypatch.setattr(followup_queue, "push_ready_native_followups", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        watch,
        "read_power_status",
        lambda **_kw: PowerStatus(on_battery=True, battery_percent=10.0, network_online=True),
    )
    snaps = iter([
        quota.Quota("test", quota.RateWindow(100, 300, 9999), None, True),
        quota.Quota("test", quota.RateWindow(0, 300, 19999), None, False),
    ])
    monkeypatch.setattr(watch, "fetch_quota", lambda *_a, **_kw: next(snaps))
    sent: list[str] = []
    monkeypatch.setattr(
        watch,
        "send_signals",
        lambda targets, _msg, **_kw: (
            sent.append(targets[0].id)
            or [DeliveryResult(targets[0], True, "ok", outcome=DeliveryOutcome.ACCEPTED)]
        ),
    )

    stop = StopEvent()
    state = watch.WatchState()
    checkpoints = 0

    def checkpoint(saved: watch.WatchState) -> None:
        nonlocal checkpoints
        checkpoints += 1
        if saved.progress.get("phase") == "retry_pending":
            stop.set()

    cfg = watch.WatchConfig(
        provider="codex",
        grace_seconds=0,
        poll_seconds=1,
        desktop_targets=(target,),
        state=state,
        checkpoint=checkpoint,
        power_policy=PowerPolicy(pause_on_battery=True),
    )
    assert watch.run_desktop_watch(cfg, stop) == 0
    assert sent == []
    assert target.key not in state.delivered
    assert checkpoints >= 2  # includes graceful shutdown checkpoint in finally

    # Suspend/resume detection logs notice and forces immediate recheck.
    class _FakeClock:
        def __init__(self, *, threshold_seconds: float = 30.0, **_kw) -> None:
            self.threshold_seconds = threshold_seconds
            self._calls = 0

        def check(self, *, expected_interval: float | None = None):
            self._calls += 1
            if self._calls == 1:
                return power.ClockJumpEvent("suspend_resume", 300.0, 300.0, utc_iso(1000.0))
            return None

        def remaining_seconds(self, _deadline: float) -> float:
            return 0.0

    logged: list[str] = []
    monkeypatch.setattr(watch, "ClockDriftMonitor", _FakeClock)
    monkeypatch.setattr(watch, "_log_status", logged.append)
    snaps2 = iter([
        quota.Quota("test", quota.RateWindow(0, 300, 19999), None, False),
    ])
    monkeypatch.setattr(watch, "fetch_quota", lambda *_a, **_kw: next(snaps2))
    stop2 = StopEvent()
    orig_wait = stop2.wait
    waits2 = 0

    def _wait_once(timeout: float):
        nonlocal waits2
        waits2 += 1
        if waits2 >= 1:
            stop2.set()
        return orig_wait(0.0)

    monkeypatch.setattr(stop2, "wait", _wait_once)
    cfg2 = watch.WatchConfig(
        provider="codex",
        grace_seconds=0,
        poll_seconds=1,
        desktop_targets=(target,),
        state=watch.WatchState(startup_checked=True),
        power_policy=PowerPolicy(),
    )
    assert watch.run_desktop_watch(cfg2, stop2) == 0
    assert any("suspend_resume" in line for line in logged)

    # Shutdown handler registration works safely on non-main thread (returns False).
    result_box: list[bool] = []
    import threading
    t = threading.Thread(target=lambda: result_box.append(install_shutdown_handlers(lambda: None)))
    t.start()
    t.join(timeout=2.0)
    assert result_box == [False]
