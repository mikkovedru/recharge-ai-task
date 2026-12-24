"""Tests for bounded, capability-aware delivery concurrency (Review item 4.6)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from recharge_ai_task import config as config_mod, followup_queue, quota, watch
from recharge_ai_task.config import AppConfig
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.pty_backend import StopEvent
from recharge_ai_task.scheduler import (
    ConcurrencyPolicy,
    DeliveryCoordinator,
    delivery_channel_for,
)
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target


def _target(
    tid: str,
    *,
    provider: str = "codex",
    kind: str = "thread",
    instance: str = "",
    tracking_key: str = "",
    send_prompt: bool = True,
    send_goal: bool = False,
) -> Target:
    return Target(
        kind=kind,
        id=tid,
        title=f"Target {tid}",
        provider=provider,
        instance=instance,
        tracking_key=tracking_key,
        cwd="/tmp/repo",
        endpoint=f"/tmp/{tid}.jsonl",
        send_prompt=send_prompt,
        send_goal=send_goal,
    )


def test_concurrency_policy_validation_and_app_config_clamping(tmp_path: Path, monkeypatch) -> None:
    policy = ConcurrencyPolicy()
    assert policy.desktop_automation == 1
    assert policy.per_session == 1
    assert policy.native_ipc == 2
    assert policy.headless == 2
    assert policy.per_provider_max == 4

    with pytest.raises(ValueError, match="desktop_automation must be 1"):
        ConcurrencyPolicy(desktop_automation=2)
    with pytest.raises(ValueError, match="per_session must be 1"):
        ConcurrencyPolicy(per_session=2)
    for bad in (0, -1, True):
        with pytest.raises(ValueError, match=">= 1"):
            ConcurrencyPolicy(native_ipc=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match=">= 1"):
            ConcurrencyPolicy(headless=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match=">= 1"):
            ConcurrencyPolicy(per_provider_max=bad)  # type: ignore[arg-type]

    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    assert AppConfig.update(max_concurrent_deliveries=9).max_concurrent_deliveries == 4
    assert AppConfig.update(max_concurrent_deliveries=0).max_concurrent_deliveries == 1
    assert AppConfig.update(max_concurrent_deliveries=3).max_concurrent_deliveries == 3
    assert AppConfig.load().max_concurrent_deliveries == 3


def test_delivery_channel_classification(tmp_path: Path, monkeypatch) -> None:
    cli_home = tmp_path / "ag-cli"
    app_home = tmp_path / "ag-app"
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(cli_home))
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(app_home))

    assert delivery_channel_for(_target("t1", provider="codex", kind="thread")) == "native_ipc"
    assert delivery_channel_for(_target("w1", provider="codex", kind="window")) == "desktop_automation"
    assert delivery_channel_for(_target("w2", provider="antigravity", kind="window")) == "desktop_automation"
    assert delivery_channel_for(_target("c1", provider="claude", kind="session")) == "headless"
    assert delivery_channel_for(_target("m1", provider="muse", kind="session")) == "headless"
    assert delivery_channel_for(_target("g1", provider="gemini", kind="session")) == "headless"
    assert delivery_channel_for(_target("o1", provider="opencode", kind="session")) == "headless"
    assert delivery_channel_for(
        _target("a1", provider="antigravity", kind="session", instance=str(cli_home))
    ) == "headless"
    assert delivery_channel_for(
        _target("a2", provider="antigravity", kind="session", instance=str(app_home))
    ) == "desktop_automation"


def test_desktop_automation_targets_never_overlap() -> None:
    coordinator = DeliveryCoordinator(ConcurrencyPolicy(native_ipc=4, headless=4))
    targets = [_target(f"w-{i}", provider="codex", kind="window") for i in range(4)]

    lock = threading.Lock()
    active = 0
    max_active = 0
    threads_seen: set[int] = set()

    def worker(target: Target) -> str:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            threads_seen.add(threading.get_ident())
        time.sleep(0.02)
        with lock:
            active -= 1
        return target.id

    results = coordinator.execute_batch(targets, worker)
    assert [target.id for target, _ in results] == [t.id for t in targets]
    assert max_active == 1
    assert len(threads_seen) == 1  # Inline execution with zero pool overhead.
    assert coordinator.active_session_lock_count == 0


def test_same_session_targets_never_overlap() -> None:
    coordinator = DeliveryCoordinator(ConcurrencyPolicy(native_ipc=3, headless=3))
    targets = [
        _target("dup", provider="codex", kind="thread"),
        _target("dup", provider="codex", kind="thread"),
        _target("other", provider="codex", kind="thread"),
        _target("dup", provider="codex", kind="thread"),
    ]

    lock = threading.Lock()
    active_by_key: dict[str, int] = {}
    max_by_key: dict[str, int] = {}

    def worker(target: Target) -> str:
        with lock:
            count = active_by_key.get(target.key, 0) + 1
            active_by_key[target.key] = count
            max_by_key[target.key] = max(max_by_key.get(target.key, 0), count)
        time.sleep(0.02)
        with lock:
            active_by_key[target.key] -= 1
        return target.id

    results = coordinator.execute_batch(targets, worker)
    assert [res for _, res in results] == ["dup", "dup", "other", "dup"]
    assert all(peak == 1 for peak in max_by_key.values())
    assert coordinator.active_session_lock_count == 0


def test_independent_native_ipc_and_headless_run_concurrently_up_to_bound() -> None:
    coordinator = DeliveryCoordinator(ConcurrencyPolicy(native_ipc=2, headless=2))
    ipc_targets = [_target(f"ipc-{i}", provider="codex", kind="thread") for i in range(4)]

    lock = threading.Lock()
    active = 0
    max_active = 0
    first_two = threading.Barrier(2, timeout=2.0)
    entered = 0

    def ipc_worker(target: Target) -> str:
        nonlocal active, max_active, entered
        with lock:
            active += 1
            max_active = max(max_active, active)
            entered += 1
            wait_barrier = entered <= 2
        if wait_barrier:
            first_two.wait()
        time.sleep(0.02)
        with lock:
            active -= 1
        return target.id

    results = coordinator.execute_batch(ipc_targets, ipc_worker)
    assert [t.id for t, _ in results] == [t.id for t in ipc_targets]
    assert max_active == 2

    headless_targets = [_target(f"h-{i}", provider="claude", kind="session") for i in range(4)]
    active = 0
    max_active = 0
    entered = 0
    first_two_headless = threading.Barrier(2, timeout=2.0)

    def headless_worker(target: Target) -> str:
        nonlocal active, max_active, entered
        with lock:
            active += 1
            max_active = max(max_active, active)
            entered += 1
            wait_barrier = entered <= 2
        if wait_barrier:
            first_two_headless.wait()
        time.sleep(0.02)
        with lock:
            active -= 1
        return target.id

    results_h = coordinator.execute_batch(headless_targets, headless_worker)
    assert [t.id for t, _ in results_h] == [t.id for t in headless_targets]
    assert max_active == 2
    assert coordinator.active_session_lock_count == 0


def test_stop_cancels_unstarted_and_mixed_batch_is_deadlock_free(tmp_path: Path, monkeypatch) -> None:
    app_home = tmp_path / "ag-app"
    cli_home = tmp_path / "ag-cli"
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(app_home))
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(cli_home))

    coordinator = DeliveryCoordinator(ConcurrencyPolicy(native_ipc=2, headless=2, per_provider_max=4))
    mixed = [
        _target("w-1", provider="codex", kind="window"),
        _target("t-1", provider="codex", kind="thread"),
        _target("t-2", provider="codex", kind="thread"),
        _target("a-desk", provider="antigravity", kind="session", instance=str(app_home)),
        _target("a-cli", provider="antigravity", kind="session", instance=str(cli_home)),
        _target("c-1", provider="claude", kind="session"),
    ]
    lock = threading.Lock()
    desktop_active = 0
    max_desktop = 0
    done_order: list[str] = []

    def mixed_worker(target: Target) -> str:
        nonlocal desktop_active, max_desktop
        channel = delivery_channel_for(target)
        if channel == "desktop_automation":
            with lock:
                desktop_active += 1
                max_desktop = max(max_desktop, desktop_active)
        time.sleep(0.02)
        if channel == "desktop_automation":
            with lock:
                desktop_active -= 1
        return target.id

    def on_result(target: Target, _res: str) -> None:
        done_order.append(target.id)

    results = coordinator.execute_batch(mixed, mixed_worker, on_result=on_result)
    assert [t.id for t, _ in results] == [t.id for t in mixed]
    assert set(done_order) == {t.id for t in mixed}
    assert max_desktop == 1
    assert coordinator.active_session_lock_count == 0

    # Stop event cancels unstarted items promptly.
    stop = StopEvent()
    started: list[str] = []
    seq_targets = [_target(f"s-{i}", provider="codex", kind="window") for i in range(4)]

    def stop_worker(target: Target) -> str:
        started.append(target.id)
        stop.set()
        return target.id

    stopped_results = coordinator.execute_batch(seq_targets, stop_worker, stop=stop)
    assert started == ["s-0"]
    assert [t.id for t, _ in stopped_results] == ["s-0"]


def test_run_desktop_watch_delivers_independent_targets_concurrently(monkeypatch) -> None:
    t1, t2, t3 = (
        _target("t-1", provider="codex", kind="thread"),
        _target("t-2", provider="codex", kind="thread"),
        _target("t-3", provider="codex", kind="thread"),
    )
    snapshots = iter([
        quota.Quota("test", quota.RateWindow(100, 300, 9999), None, True),
        quota.Quota("test", quota.RateWindow(0, 300, 19999), None, False),
    ])
    monkeypatch.setattr(watch, "discover_codex", lambda _path: "codex")
    monkeypatch.setattr(watch, "fetch_quota", lambda *_a, **_kw: next(snapshots))
    monkeypatch.setattr(watch, "quota_stopped_targets", lambda *_a, **_kw: (set(), []))
    monkeypatch.setattr(followup_queue, "push_ready_native_followups", lambda *_a, **_kw: [])
    monkeypatch.setattr(watch, "AppConfig", config_mod.AppConfig)

    lock = threading.Lock()
    active = 0
    max_active = 0
    barrier = threading.Barrier(2, timeout=2.0)
    entered = 0
    delivered_ids: list[str] = []
    stop = StopEvent()

    def fake_send(targets, _message, **_kw):
        nonlocal active, max_active, entered
        target = targets[0]
        with lock:
            active += 1
            max_active = max(max_active, active)
            entered += 1
            should_sync = entered <= 2
        if should_sync:
            barrier.wait()
        time.sleep(0.02)
        with lock:
            active -= 1
            delivered_ids.append(target.id)
        return [DeliveryResult(target, True, "ok", outcome=DeliveryOutcome.ACCEPTED, completed_actions=("prompt",))]

    monkeypatch.setattr(watch, "send_signals", fake_send)
    state = watch.WatchState()

    def checkpoint(saved_state: watch.WatchState) -> None:
        if {t1.key, t2.key, t3.key}.issubset(saved_state.delivered):
            stop.set()

    cfg = watch.WatchConfig(
        provider="codex",
        grace_seconds=0,
        poll_seconds=1,
        desktop_targets=(t1, t2, t3),
        state=state,
        checkpoint=checkpoint,
        concurrency_policy=ConcurrencyPolicy(native_ipc=2, headless=2),
    )
    assert watch.run_desktop_watch(cfg, stop) == 0
    assert max_active == 2
    assert set(delivered_ids) == {"t-1", "t-2", "t-3"}
    assert state.delivered == {t1.key, t2.key, t3.key}
    assert state.in_flight is None
