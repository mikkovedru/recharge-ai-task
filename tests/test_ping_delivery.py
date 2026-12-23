"""Unit tests for headless ping delivery, scheduler, ActivityLog, and tray integration."""

from __future__ import annotations

import os
os.environ.setdefault("PYSTRAY_BACKEND", "dummy")

import json
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from recharge_ai_task import ping_delivery as pd
from recharge_ai_task import tray, tray_control
from recharge_ai_task.activity import ActivityLog, display_event
from recharge_ai_task.config import AppConfig, config_dir
from recharge_ai_task.pings import PingConfig, PingStore
from recharge_ai_task.quota import Quota, RateWindow, quota_to_snapshot
from recharge_ai_task.watch import WatchState


def _quota(used: float, duration_mins: int, resets_at: int, *, label: str = "", group: str = "") -> Quota:
    return Quota(
        plan_type="test",
        primary=RateWindow(used, duration_mins, resets_at, label=label, group=group),
        secondary=None,
        rate_limit_reached=False,
    )


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_ping_sandbox_dir_created_under_config_dir():
    sandbox = pd.ping_sandbox_dir()
    assert sandbox == config_dir() / "ping-sandbox"
    assert sandbox.is_dir()


def test_build_ping_command_all_providers_and_missing_exe(monkeypatch):
    monkeypatch.setattr(pd, "discover_codex", lambda explicit=None: "/bin/codex")
    monkeypatch.setattr("recharge_ai_task.claude.discover_claude", lambda explicit=None: "/bin/claude")
    monkeypatch.setattr("recharge_ai_task.muse.discover_muse", lambda explicit=None: "/bin/muse")
    monkeypatch.setattr("recharge_ai_task.google_ai.discover_google_cli", lambda provider, explicit=None: f"/bin/{provider}")
    monkeypatch.setattr("recharge_ai_task.opencode.discover_opencode", lambda explicit=None: "/bin/opencode")
    cfg = AppConfig()

    primary, fallback, env = pd.build_ping_command(
        PingConfig(id="1", provider="codex", model="gpt-5", effort="minimal", profile="/tmp/codex-prof", message="ok?"),
        cfg,
    )
    assert primary == [
        "/bin/codex", "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
        "-m", "gpt-5", "-c", 'model_reasoning_effort="minimal"', "ok?",
    ]
    assert "--ephemeral" not in fallback and fallback[0:2] == ["/bin/codex", "exec"]
    assert env["CODEX_HOME"] == "/tmp/codex-prof"

    primary, fallback, env = pd.build_ping_command(
        PingConfig(id="2", provider="claude", model="haiku", profile="/tmp/claude-prof"),
        cfg,
    )
    assert primary == [
        "/bin/claude", "--print", "--output-format", "json", "--no-session-persistence",
        "--max-turns", "1", "--tools", "", "--model", "haiku", "--effort", "low", "Reply with only: ok",
    ]
    assert fallback == [
        "/bin/claude", "--print", "--output-format", "json", "--max-turns", "1", "--model", "haiku", "Reply with only: ok",
    ]
    assert env["CLAUDE_CONFIG_DIR"] == "/tmp/claude-prof"

    primary, fallback, env = pd.build_ping_command(PingConfig(id="3", provider="muse", model="m1"), cfg)
    assert primary == [
        "/bin/muse", "exec", "--json", "--preset", "empty", "--no-session-log",
        "--max-model-steps", "1", "--max-tool-output-bytes", "0",
        "--disable-web-tools", "--disable-reminders", "--disable-request-user-input",
        "--no-foreign-personal-context", "--approval-mode", "never",
        "--approval-judge", "off", "--no-parallel-tool-calls",
        "--reasoning-effort", "none", "--model", "m1", "Reply with only: ok",
    ]
    assert fallback == ["/bin/muse", "exec", "--json", "--model", "m1", "Reply with only: ok"]
    assert env["MUSE_NO_AUTO_UPDATE"] == "1"

    primary, fallback, _ = pd.build_ping_command(PingConfig(id="4", provider="antigravity", effort="medium"), cfg)
    assert primary == [
        "/bin/antigravity", "--output-format", "stream-json", "--disable-slash-commands",
        "--effort", "medium", "--print=Reply with only: ok",
    ]
    assert fallback == ["/bin/antigravity", "--output-format", "stream-json", "--print=Reply with only: ok"]

    primary, fallback, _ = pd.build_ping_command(PingConfig(id="5", provider="gemini", model="flash"), cfg)
    assert primary == ["/bin/gemini", "--output-format", "stream-json", "--model", "flash", "-p", "Reply with only: ok"]
    assert fallback is None

    primary, fallback, _ = pd.build_ping_command(PingConfig(id="6", provider="opencode", model="free"), cfg)
    assert primary == ["/bin/opencode", "run", "--format", "json", "--model", "free", "Reply with only: ok"]
    assert fallback is None

    def missing(explicit=None):
        raise FileNotFoundError("not found")

    monkeypatch.setattr(pd, "discover_codex", missing)
    with pytest.raises(RuntimeError, match="codex executable not found"):
        pd.build_ping_command(PingConfig(id="x", provider="codex"), cfg)


def test_send_ping_quota_verification_fallback_and_errors(monkeypatch):
    monkeypatch.setattr(pd, "discover_codex", lambda explicit=None: "/bin/codex")
    monkeypatch.setattr("recharge_ai_task.google_ai.discover_google_cli", lambda provider, explicit=None: f"/bin/{provider}")

    calls = []

    def ok_runner(cmd, *, env, cwd, timeout):
        calls.append((cmd, cwd, timeout))
        return _cp(0, stdout='{"result":"ok"}')

    ping = PingConfig(id="p1", provider="codex", mode="auto_weekly")
    future_reset = int(time.time()) + 3600
    result = pd.send_ping(
        ping,
        AppConfig(),
        source="manual",
        runner=ok_runner,
        quota_fetcher=lambda prov, cfg: _quota(1, 10080, future_reset),
    )
    assert result.ok and result.status == "started" and result.timer_started
    assert result.quota_resets_at == future_reset
    assert calls[0][1] == pd.ping_sandbox_dir()

    events = ActivityLog().read()
    assert len(events) == 1
    assert events[0]["action"] == "ping"
    assert events[0]["provider"] == "codex"
    assert events[0]["source"] == "manual"
    assert events[0]["status"] == "ok"
    assert events[0]["title"] == ping.display_name()
    assert events[0]["message"] == ping.message
    rendered, _ = display_event(events[0])
    assert "Ping: ok" in rendered

    # Unstarted quota after ping -> status="ok", timer_started=False.
    unconfirmed = pd.send_ping(
        ping,
        AppConfig(),
        runner=ok_runner,
        quota_fetcher=lambda prov, cfg: _quota(0, 10080, 0),
        record_log=False,
    )
    assert unconfirmed.ok and unconfirmed.status == "ok" and not unconfirmed.timer_started

    # Unknown flag triggers single fallback retry.
    seen_cmds = []

    def fallback_runner(cmd, *, env, cwd, timeout):
        seen_cmds.append(cmd)
        if "--ephemeral" in cmd:
            return _cp(2, stderr="error: unexpected argument '--ephemeral'")
        return _cp(0, stdout="ok")

    fb = pd.send_ping(ping, AppConfig(), runner=fallback_runner, verify_quota=False, record_log=False)
    assert fb.ok and fb.status == "ok"
    assert len(seen_cmds) == 2
    assert "--ephemeral" in seen_cmds[0] and "--ephemeral" not in seen_cmds[1]

    # Non-flag failure does not retry fallback.
    non_flag_cmds = []

    def auth_fail_runner(cmd, *, env, cwd, timeout):
        non_flag_cmds.append(cmd)
        return _cp(1, stderr="Authentication failed")

    failed = pd.send_ping(ping, AppConfig(), runner=auth_fail_runner, verify_quota=False)
    assert not failed.ok and failed.status == "error" and "Authentication failed" in failed.detail
    assert len(non_flag_cmds) == 1
    assert ActivityLog().read()[-1]["status"] == "error"

    # Exit code 0 with JSON/NDJSON error payload is treated as error.
    for payload in (
        '{"is_error": true, "result": "rate limit"}',
        '{"type": "init"}\n{"type": "error", "message": "quota exceeded"}',
        '{"error": {"message": "bad key"}}',
    ):
        err = pd.send_ping(
            ping,
            AppConfig(),
            runner=lambda cmd, *, env, cwd, timeout, out=payload: _cp(0, stdout=out),
            verify_quota=False,
            record_log=False,
        )
        assert not err.ok and err.status == "error"

    # Timeout handled cleanly.
    def timeout_runner(cmd, *, env, cwd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    to = pd.send_ping(ping, AppConfig(), timeout=5, runner=timeout_runner, verify_quota=False, record_log=False)
    assert not to.ok and to.status == "error" and "5s" in to.detail

    # Non-quota provider skips quota fetch completely.
    fetched = []
    gem_res = pd.send_ping(
        PingConfig(id="g", provider="gemini", mode="auto_weekly"),
        AppConfig(),
        runner=ok_runner,
        quota_fetcher=lambda prov, cfg: fetched.append(prov),
        record_log=False,
    )
    assert gem_res.ok and gem_res.status == "ok" and fetched == []


def test_fetch_provider_quota_handles_supported_unsupported_and_errors(monkeypatch):
    q = _quota(10, 300, 9999)
    monkeypatch.setattr(pd, "fetch_quota", lambda path=None: q)
    monkeypatch.setattr("recharge_ai_task.claude.fetch_claude_quota", lambda: q)
    monkeypatch.setattr("recharge_ai_task.muse.fetch_muse_quota", lambda path=None: q)
    monkeypatch.setattr("recharge_ai_task.antigravity.fetch_antigravity_quota", lambda path=None: q)

    for prov in ("codex", "claude", "muse", "antigravity"):
        assert pd.fetch_provider_quota(prov, AppConfig()) == q
    for prov in ("gemini", "opencode"):
        assert pd.fetch_provider_quota(prov, AppConfig()) is None

    def boom(path=None):
        raise RuntimeError("offline")

    monkeypatch.setattr(pd, "fetch_quota", boom)
    assert pd.fetch_provider_quota("codex", AppConfig()) is None


def test_scheduler_caches_quota_and_rechecks_expired_window(tmp_path):
    store = PingStore(tmp_path / "pings.sqlite")
    now = [10_000.0]
    fetch_calls = []
    sent_ids = []

    p_wk = store.save(PingConfig(id="wk", provider="codex", mode="auto_weekly", delay_seconds=15))
    p_5h = store.save(PingConfig(id="5h", provider="codex", mode="auto_5h", delay_seconds=15))

    # Active weekly + active 5h -> one quota fetch shared across both pings.
    active_quota = Quota(
        "pro",
        RateWindow(10, 300, int(now[0] + 3600)),
        RateWindow(20, 10080, int(now[0] + 86400)),
        False,
    )
    sched = pd.PingScheduler(
        store,
        config_loader=AppConfig,
        sender=lambda ping, cfg, **kw: (sent_ids.append(ping.id), pd.PingResult(True, "started", "ok", True, int(now[0] + 5000)))[1],
        quota_fetcher=lambda prov, cfg: (fetch_calls.append(prov), active_quota)[1],
        now_fn=lambda: now[0],
    )
    assert sched.run_once() == []
    assert fetch_calls == ["codex"]
    assert store.get(p_wk.id).next_run_at == now[0] + 86415
    assert store.get(p_5h.id).next_run_at == now[0] + 3615

    # Fresh cached quota reports expired, fresh fetch reports active -> no redundant ping!
    expired_quota = Quota("pro", RateWindow(100, 300, int(now[0] - 60)), RateWindow(20, 10080, int(now[0] + 86400)), False)
    fresh_active = Quota("pro", RateWindow(1, 300, int(now[0] + 18000)), RateWindow(20, 10080, int(now[0] + 86400)), False)
    fresh_calls = []
    sched_cache = pd.PingScheduler(
        store,
        config_loader=AppConfig,
        sender=lambda ping, cfg, **kw: (sent_ids.append(ping.id), pd.PingResult(True, "started", "ok", True, int(now[0] + 18000)))[1],
        quota_fetcher=lambda prov, cfg: (fresh_calls.append(prov), fresh_active)[1],
        quota_cache_provider=lambda prov: (expired_quota, now[0] - 10),
        now_fn=lambda: now[0],
        quota_cache_ttl=45.0,
    )
    assert sched_cache.run_once() == []
    assert fresh_calls == ["codex"]
    assert sent_ids == []
    assert store.get(p_5h.id).next_run_at == now[0] + 18015


def test_scheduler_lifecycle_once_skip_and_error_backoff(tmp_path):
    store = PingStore(tmp_path / "pings.sqlite")
    now = [20_000.0]

    # Once ping disabled after success.
    once = store.save(PingConfig(
        id="once", provider="gemini", mode="specific_time", schedule_kind="once",
        once_at=time.strftime("%Y-%m-%d %H:%M", time.localtime(now[0] - 60)),
    ))
    sched = pd.PingScheduler(
        store,
        config_loader=AppConfig,
        sender=lambda ping, cfg, **kw: pd.PingResult(True, "ok", "Ping sent"),
        now_fn=lambda: now[0],
    )
    res = sched.run_once()
    assert len(res) == 1 and res[0][0] == "once" and res[0][1].ok
    updated_once = store.get(once.id)
    assert not updated_once.enabled and updated_once.ping_count == 1 and updated_once.next_run_at is None

    # Specific-time skip_if_active records skipped and disables if once.
    once_skip = store.save(PingConfig(
        id="once-skip", provider="codex", mode="specific_time", schedule_kind="once",
        once_at=time.strftime("%Y-%m-%d %H:%M", time.localtime(now[0] - 60)),
        skip_if_active=True,
    ))
    sched_skip = pd.PingScheduler(
        store,
        config_loader=AppConfig,
        sender=lambda ping, cfg, **kw: pytest.fail("Should not send when skipped"),
        quota_fetcher=lambda prov, cfg: _quota(5, 10080, int(now[0] + 3600)),
        now_fn=lambda: now[0],
    )
    res_skip = sched_skip.run_once()
    assert res_skip == [("once-skip", pd.PingResult(True, "skipped", "Quota timer already active"))]
    saved_skip = store.get(once_skip.id)
    assert saved_skip.last_status == "skipped" and not saved_skip.enabled

    # Error increments consecutive_errors and schedules backoff.
    failing = store.save(PingConfig(id="fail", provider="opencode", mode="auto_5h"))
    sched_err = pd.PingScheduler(
        store,
        config_loader=AppConfig,
        sender=lambda ping, cfg, **kw: pd.PingResult(False, "error", "boom"),
        now_fn=lambda: now[0],
    )
    sched_err.run_once()
    err_row = store.get(failing.id)
    assert err_row.last_status == "error" and err_row.consecutive_errors == 1
    assert err_row.next_run_at == now[0] + 60

    # Background thread start / status / wake / stop.
    sched_bg = pd.PingScheduler(store, config_loader=AppConfig, tick_seconds=5.0, now_fn=lambda: now[0])
    sched_bg.start()
    try:
        st = sched_bg.status()
        assert st["running"] is True and st["enabled_count"] == 1 and st["total_count"] == 3
        sched_bg.wake()
    finally:
        sched_bg.stop(timeout=2.0)
    assert sched_bg.status()["running"] is False


def test_scheduler_serializes_same_provider(tmp_path):
    store = PingStore(tmp_path / "pings.sqlite")
    p1 = store.save(PingConfig(id="p1", provider="gemini", mode="auto_weekly"))
    p2 = store.save(PingConfig(id="p2", provider="gemini", mode="auto_5h"))
    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def slow_sender(ping, cfg, **kw):
        nonlocal in_flight, max_in_flight
        with guard:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        if ping.id == p1.id:
            entered.set()
            release.wait(timeout=2.0)
        with guard:
            in_flight -= 1
        return pd.PingResult(True, "ok", "done")

    sched = pd.PingScheduler(store, config_loader=AppConfig, sender=slow_sender)
    t1 = threading.Thread(target=sched.trigger_now, args=(p1.id,))
    t2 = threading.Thread(target=sched.trigger_now, args=(p2.id,))
    t1.start()
    assert entered.wait(timeout=2.0)
    t2.start()
    time.sleep(0.1)
    assert max_in_flight == 1
    release.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert max_in_flight == 1
    assert store.get(p1.id).ping_count == 1
    assert store.get(p2.id).ping_count == 1


def test_tray_control_payload_compat_and_ping_commands(monkeypatch):
    # Existing 1-arg handlers continue to work unchanged.
    server_legacy = tray_control.ControlServer(lambda cmd: {"cmd": cmd})
    server_legacy.start()
    try:
        assert tray_control.request("status") == {"cmd": "status"}
    finally:
        server_legacy.close()

    # TrayApp exposes pings status, ping_sync, ping_now, and cached watch quota for single & multi-provider.
    app = tray.TrayApp()
    saved = app._ping_scheduler.store.save(PingConfig(id="tp1", provider="codex", mode="auto_weekly"))

    triggered = threading.Event()
    monkeypatch.setattr(
        app._ping_scheduler,
        "trigger_now",
        lambda ping_id, source="manual": (triggered.set(), pd.PingResult(True, "ok", "done"))[1],
    )

    server = tray_control.ControlServer(app.control)
    server.start()
    try:
        status = tray_control.request("status")
        assert status["pings"]["total_count"] == 1
        assert tray_control.request("ping_sync")["ok"] is True
        assert tray_control.request("ping_now", ping_id="missing") == {"ok": False, "error": "Ping not found"}
        started = tray_control.request("ping_now", ping_id=saved.id)
        assert started == {"ok": True, "started": True, "ping_id": saved.id}
        assert triggered.wait(timeout=2.0)
    finally:
        server.close()

    # Cached watch quota reads single-provider and multi-provider progress snapshots.
    snap = quota_to_snapshot(_quota(12, 300, 123456))
    now = time.time()
    app._watch_thread = SimpleNamespace(is_alive=lambda: True)
    app._watch_settings = {"provider": "codex"}
    app._watch_state = WatchState(progress={"quota_snapshot": snap, "checked_at": now})
    cached_q, fetched_at = app._cached_watch_quota("codex")
    assert cached_q is not None and cached_q.primary.resets_at == 123456 and fetched_at == now
    assert app._cached_watch_quota("claude") == (None, 0.0)

    app._watch_state = WatchState(progress={
        "providers": {"claude": {"quota_snapshot": snap, "checked_at": now}},
    })
    cached_claude, _ = app._cached_watch_quota("claude")
    assert cached_claude is not None and cached_claude.primary.used_percent == 12

    app._watch_thread = SimpleNamespace(is_alive=lambda: False)
    assert app._cached_watch_quota("claude") == (None, 0.0)


def test_codex_ping_quota_fetch_forwards_profile(tmp_path, monkeypatch):
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(profile_a))

    calls = []
    q = _quota(10, 300, 99999)

    def fake_fetch(codex_path=None, timeout=15, codex_home=None):
        calls.append((codex_path, codex_home))
        return q

    monkeypatch.setattr(pd, "fetch_quota", fake_fetch)
    assert pd.fetch_provider_quota("codex", AppConfig(), profile=str(profile_b)) == q
    assert calls == [(AppConfig().codex_path, str(profile_b))]

    calls.clear()
    monkeypatch.setattr(pd, "_discover_executable", lambda _prov, _cfg: "/fake/codex")
    ping_b = PingConfig(id="pb", provider="codex", mode="auto_5h", profile=str(profile_b))
    res = pd.send_ping(
        ping_b,
        AppConfig(),
        runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
        record_log=False,
    )
    assert res.ok and res.timer_started
    assert calls == [(AppConfig().codex_path, str(profile_b))]

    # Scheduler keeps sweep cache and tray cache isolated per Codex profile.
    calls.clear()
    store = PingStore(tmp_path / "pings.sqlite")
    store.save(PingConfig(id="pa", provider="codex", mode="auto_5h", profile=str(profile_a)))
    store.save(PingConfig(id="pb", provider="codex", mode="auto_5h", profile=str(profile_b)))
    sched = pd.PingScheduler(
        store,
        config_loader=AppConfig,
        quota_fetcher=pd.fetch_provider_quota,
        quota_cache_provider=lambda _prov: (q, 1000.0),
        now_fn=lambda: 1000.0,
    )
    sched.run_once()
    assert calls == [(AppConfig().codex_path, str(profile_b))]
