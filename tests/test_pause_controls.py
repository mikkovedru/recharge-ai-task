"""Tests for global Pause all and per-provider pause controls."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from recharge_ai_task import followup_queue as fq
from recharge_ai_task import tray_control
from recharge_ai_task.config import AppConfig
from recharge_ai_task.scheduler.lifecycle import TaskLifecycleState, collect_scheduled_tasks
from recharge_ai_task.targets import Target


def _codex_target(tmp_path, thread_id: str = "t-codex") -> Target:
    return Target(
        kind="thread",
        id=thread_id,
        title="Codex thread",
        instance=str(tmp_path / "codex"),
        cwd=str(tmp_path),
        provider="codex",
        send_prompt=True,
        send_goal=False,
        task_status="Idle",
        goal_status="No goal",
    )


def _claude_target(tmp_path, session_id: str = "11111111-1111-4111-8111-111111111111") -> Target:
    transcript = tmp_path / f"{session_id}.jsonl"
    transcript.write_text("{}", encoding="utf-8")
    return Target(
        kind="session",
        id=session_id,
        title="Claude chat",
        instance=str(tmp_path),
        endpoint=str(transcript),
        cwd=str(tmp_path),
        provider="claude",
        send_prompt=True,
        send_goal=False,
        task_status="Saved",
        goal_status="Unavailable",
    )


def test_app_config_pause_persistence_and_normalization():
    cfg = AppConfig._from_dict({"global_paused": True, "paused_providers": ["CLAUDE", "claude", "bogus", "codex", 123]})
    assert cfg.global_paused is True
    assert cfg.paused_providers == ["claude", "codex"]
    assert cfg.is_provider_paused("claude") is True
    assert cfg.is_provider_paused("gemini") is True  # global pause covers all providers

    AppConfig.set_global_paused(False)
    AppConfig.set_provider_paused("claude", True)
    AppConfig.set_provider_paused("claude", True)
    loaded = AppConfig.load()
    assert loaded.global_paused is False
    assert loaded.paused_providers == ["claude"]
    assert loaded.is_provider_paused("claude") is True
    assert loaded.is_provider_paused("codex") is False

    AppConfig.set_provider_paused("claude", False)
    assert AppConfig.load().paused_providers == []

    with pytest.raises(ValueError, match="Unknown provider"):
        AppConfig.set_provider_paused("not_a_provider", True)


def test_followup_queue_respects_global_and_per_provider_pause(tmp_path, monkeypatch):
    codex = _codex_target(tmp_path)
    claude = _claude_target(tmp_path)
    codex_item = fq.add_followup(codex, kind="message", text="Codex step", delivery_mode="watched")
    claude_item = fq.add_followup(claude, kind="message", text="Claude step", delivery_mode="watched")

    sent: list[str] = []
    monkeypatch.setattr("recharge_ai_task.target_delivery._send_thread", lambda t, msg, **kw: sent.append(f"codex:{msg}") or t)
    monkeypatch.setattr("recharge_ai_task.session_delivery.continue_session", lambda t, msg, **kw: sent.append(f"claude:{msg}") or "ok")

    # Global pause withholds both providers.
    res_codex = fq._dispatch_codex_watched(codex, codex_item, source="automatic", global_paused=True, paused_providers=frozenset())
    res_claude = fq._dispatch_session_watched(claude, claude_item, source="automatic", global_paused=True, paused_providers=frozenset())
    assert res_codex.status == "skipped" and "paused globally" in res_codex.detail.lower()
    assert res_claude.status == "skipped" and "paused globally" in res_claude.detail.lower()
    assert sent == []

    # Per-provider pause withholds ONLY claude while allowing codex to dispatch.
    res_claude_p = fq._dispatch_session_watched(claude, claude_item, source="automatic", global_paused=False, paused_providers=frozenset({"claude"}))
    assert res_claude_p.status == "skipped" and "paused for claude" in res_claude_p.detail.lower()
    assert sent == []

    res_codex_ok = fq._dispatch_codex_watched(codex, codex_item, source="automatic", global_paused=False, paused_providers=frozenset({"claude"}))
    assert res_codex_ok.status == "sent"
    assert sent == ["codex:Codex step"]


def test_watch_withholds_delivery_when_paused(tmp_path, monkeypatch):
    from recharge_ai_task import quota as quota_mod
    from recharge_ai_task import target_delivery
    from recharge_ai_task import watch

    codex = _codex_target(tmp_path)
    claude = _claude_target(tmp_path)
    blocked_quota = quota_mod.Quota("codex", quota_mod.RateWindow(100, 300, 1000.0), None, True)
    open_quota = quota_mod.Quota("codex", quota_mod.RateWindow(10, 300, 2000.0), None, False)

    sent: list[str] = []
    monkeypatch.setattr(target_delivery, "send_signals", lambda targets, *a, **kw: [sent.append(t.provider) or target_delivery.DeliveryResult(t, True, "ok") for t in targets])
    monkeypatch.setattr(watch, "discover_codex", lambda *a, **kw: "codex")
    monkeypatch.setattr(watch, "fetch_quota", lambda *a, **kw: next(quotas))
    quotas = iter([blocked_quota, open_quota, open_quota])

    stop = watch.StopEvent()
    calls = {"n": 0}

    def fake_settings():
        calls["n"] += 1
        return AppConfig(
            desktop_targets=[codex.to_dict(), claude.to_dict()],
            global_paused=True,
            paused_providers=["claude"],
        )

    def after_wait(*_a, **_kw):
        if calls["n"] >= 1:
            stop.set()

    monkeypatch.setattr(stop, "wait", after_wait)
    watch.run_desktop_watch(
        watch.WatchConfig(
            desktop_targets=(codex,),
            continue_prompt="Continue",
            poll_seconds=1,
            grace_seconds=0,
            provider="codex",
            settings_provider=fake_settings,
        ),
        stop,
    )
    assert sent == []


def test_collect_scheduled_tasks_marks_paused_conditions(tmp_path):
    codex = _codex_target(tmp_path)
    claude = _claude_target(tmp_path)
    cfg_provider = AppConfig(
        desktop_targets=[codex.to_dict(), claude.to_dict()],
        recipient_keys=[codex.key, claude.key],
        global_paused=False,
        paused_providers=["claude"],
    )
    cfg_provider.save()
    fq.add_followup(claude, kind="message", text="Paused follow-up", delivery_mode="watched")

    tasks = collect_scheduled_tasks(cfg_provider, now=1000.0)
    by_provider = {}
    for task in tasks:
        by_provider.setdefault(task.provider, []).append(task)
    assert all(t.state is TaskLifecycleState.WAITING_FOR_CONDITIONS and "Provider paused" in t.conditions for t in by_provider["claude"])
    assert all("Provider paused" not in t.conditions and "Paused globally" not in t.conditions for t in by_provider["codex"])

    cfg_global = replace(cfg_provider, global_paused=True)
    global_tasks = collect_scheduled_tasks(cfg_global, now=1000.0)
    assert global_tasks
    assert all(t.state is TaskLifecycleState.WAITING_FOR_CONDITIONS and "Paused globally" in t.conditions for t in global_tasks)


def test_tray_control_pause_commands_and_status(monkeypatch):
    try:
        from recharge_ai_task.tray import TrayApp
    except (ImportError, SystemExit):
        pytest.skip("Tray optional dependency (PIL/pystray) unavailable on this interpreter")
    app = TrayApp()
    app._icon = None
    monkeypatch.setattr(app, "_sync_saved_watch", lambda _cfg: None)

    st = app.control("pause_all")
    assert st["global_paused"] is True
    assert AppConfig.load().global_paused is True

    st = app.control("pause_provider", provider="claude")
    assert st["paused_providers"] == ["claude"]
    assert AppConfig.load().paused_providers == ["claude"]

    st = app.control("resume_all")
    assert st["global_paused"] is False
    assert st["paused_providers"] == ["claude"]

    st = app.control("resume_provider", provider="claude")
    assert st["paused_providers"] == []

    # watch_restart_settings excludes pause state so toggling never triggers worker restart.
    ws_off = tray_control.watch_settings(AppConfig(global_paused=False, paused_providers=[]))
    ws_on = tray_control.watch_settings(AppConfig(global_paused=True, paused_providers=["claude"]))
    assert ws_off["global_paused"] is False and ws_on["global_paused"] is True
    assert ws_on["paused_providers"] == ["claude"]
    assert tray_control.watch_restart_settings(ws_off) == tray_control.watch_restart_settings(ws_on)


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_pause_all_and_provider_pause_controls():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
w = make()
try:
    assert "Ctrl+Shift+P" in (w.pause_all_button.get_tooltip_text() or "")
    assert w.pause_all_button.get_label() == "Pause all"
    assert not w.pause_all_button.get_style_context().has_class("pause-all-active")
    assert set(w.provider_pause_buttons) >= {"codex", "claude", "muse", "gemini", "antigravity", "opencode"}

    # Toggle global Pause all -> persists, highlights button, updates label & tooltip.
    w.pause_all_button.clicked(); pump(w)
    assert AppConfig.load().global_paused is True
    assert w.pause_all_button.get_label() == "Resume all"
    assert w.pause_all_button.get_style_context().has_class("pause-all-active")
    assert "Ctrl+Shift+P" in (w.pause_all_button.get_tooltip_text() or "")

    # Toggle per-provider pause for claude -> leaves codex unpaused.
    claude_btn = w.provider_pause_buttons["claude"]
    codex_btn = w.provider_pause_buttons["codex"]
    assert "without affecting other providers" in (claude_btn.get_tooltip_text() or "")
    claude_btn.set_active(True); pump(w)
    assert AppConfig.load().paused_providers == ["claude"]
    assert claude_btn.get_style_context().has_class("provider-pause-active")
    assert not codex_btn.get_style_context().has_class("provider-pause-active")
    assert w.provider_pause_menu_label.get_text() == "Paused (1)"

    # Resume global pause -> claude remains individually paused.
    w.pause_all_button.clicked(); pump(w)
    loaded = AppConfig.load()
    assert loaded.global_paused is False
    assert loaded.paused_providers == ["claude"]
    assert w.pause_all_button.get_label() == "Pause all"
    assert not w.pause_all_button.get_style_context().has_class("pause-all-active")

    # Unpause claude.
    claude_btn.set_active(False); pump(w)
    assert AppConfig.load().paused_providers == []
    assert w.provider_pause_menu_label.get_text() == "Pause providers..."
finally:
    w.destroy()
''')
