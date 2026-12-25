"""Unit tests for quota-aware ping config, SQLite persistence, and scheduling."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import sqlite3

import pytest

from recharge_ai_task.pings import (
    DEFAULT_DELAY_SECONDS,
    DEFAULT_MODE_COLORS,
    DEFAULT_PING_MESSAGE,
    PING_COLOR_PRESETS,
    PING_MODES,
    PING_MODE_LABELS,
    QUOTA_TRACKED_PROVIDERS,
    SPECIFIC_REPEAT_KINDS,
    WEEKDAY_NAMES,
    PingConfig,
    PingStore,
    contrast_foreground,
    evaluate_ping,
    format_countdown,
    in_active_hours,
    next_active_start,
    next_specific_time,
    normalize_hex_color,
    resolve_display_color,
    select_quota_window,
)
from recharge_ai_task.quota import Quota, RateWindow


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


def _quota(primary: RateWindow, secondary: RateWindow | None = None, additional: tuple[RateWindow, ...] = ()) -> Quota:
    return Quota(
        plan_type="test",
        primary=primary,
        secondary=secondary,
        rate_limit_reached=False,
        additional=additional,
    )


def test_constants_and_color_presets():
    assert PING_MODES == ("auto_weekly", "auto_5h", "specific_time")
    assert set(PING_MODE_LABELS) == set(PING_MODES)
    assert SPECIFIC_REPEAT_KINDS == ("weekly", "daily", "once")
    assert DEFAULT_PING_MESSAGE == "Reply with only: ok"
    assert DEFAULT_DELAY_SECONDS == 15
    assert WEEKDAY_NAMES == ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    assert QUOTA_TRACKED_PROVIDERS == frozenset({"codex", "claude", "muse", "antigravity"})
    assert len(PING_COLOR_PRESETS) == 8
    assert [preset[0] for preset in PING_COLOR_PRESETS] == [
        "blue", "teal", "purple", "amber", "green", "coral", "indigo", "slate",
    ]
    assert DEFAULT_MODE_COLORS == {
        "auto_weekly": "#1a73e8",
        "auto_5h": "#00796b",
        "specific_time": "#7b1fa2",
    }


def test_color_helpers_normalize_resolve_and_contrast():
    assert normalize_hex_color("#ABC") == "#aabbcc"
    assert normalize_hex_color("  #1A73E8 ") == "#1a73e8"
    assert normalize_hex_color("invalid", fallback="#00796b") == "#00796b"
    assert normalize_hex_color("", fallback="#f0c") == "#ff00cc"
    assert normalize_hex_color("bad", fallback="also-bad") == "#1a73e8"

    # Presets map between light and dark pairs regardless of input variant.
    assert resolve_display_color("#1a73e8", dark=False) == "#1a73e8"
    assert resolve_display_color("#1a73e8", dark=True) == "#64b5f6"
    assert resolve_display_color("#64b5f6", dark=False) == "#1a73e8"
    assert resolve_display_color("#64b5f6", dark=True) == "#64b5f6"

    # Custom colors stay unchanged when readable, and lift/darken when extreme.
    assert resolve_display_color("#2e7d32", dark=False) == "#2e7d32"
    lifted = resolve_display_color("#000044", dark=True)
    darkened = resolve_display_color("#ffff99", dark=False)
    assert lifted != "#000044"
    assert darkened != "#ffff99"
    # Lifting dark navy keeps blue as the dominant channel.
    assert int(lifted[5:7], 16) > int(lifted[1:3], 16)
    # Darkening pale yellow keeps red & green above blue.
    assert int(darkened[1:3], 16) > int(darkened[5:7], 16)
    assert int(darkened[3:5], 16) > int(darkened[5:7], 16)

    assert contrast_foreground("#1a73e8") == "#ffffff"
    assert contrast_foreground("#ffb74d") == "#111111"
    assert contrast_foreground("#000000") == "#ffffff"
    assert contrast_foreground("#ffffff") == "#111111"


def test_ping_config_display_helpers_and_validation():
    weekly = PingConfig(id="1", provider="codex", mode="auto_weekly")
    assert weekly.effective_color() == "#1a73e8"
    assert weekly.schedule_badge() == "Weekly"
    assert weekly.display_name() == "Codex · Weekly"

    five_h = PingConfig(id="2", provider="claude", mode="auto_5h", label=" Morning 5h ", color="#0f0")
    assert five_h.effective_color() == "#00ff00"
    assert five_h.schedule_badge() == "5h"
    assert five_h.display_name() == "Morning 5h"

    spec_weekly = PingConfig(id="3", provider="antigravity", mode="specific_time", schedule_kind="weekly", weekdays=(3, 0, 0), time_of_day="08:00")
    assert spec_weekly.schedule_badge() == "Mon, Thu 08:00"
    assert spec_weekly.display_name() == "Antigravity · Mon, Thu 08:00"

    spec_daily = PingConfig(id="4", provider="gemini", mode="specific_time", schedule_kind="daily", time_of_day="09:30")
    assert spec_daily.schedule_badge() == "Daily 09:30"

    spec_once = PingConfig(id="5", provider="opencode", mode="specific_time", schedule_kind="once", once_at="2026-12-28 08:00")
    assert spec_once.schedule_badge() == "Once 2026-12-28 08:00"

    weekly.validate()
    spec_weekly.validate()
    spec_daily.validate()
    spec_once.validate()

    with pytest.raises(ValueError, match="provider"):
        PingConfig(id="x", provider="unknown").validate()
    with pytest.raises(ValueError, match="mode"):
        PingConfig(id="x", provider="codex", mode="hourly").validate()
    with pytest.raises(ValueError, match="schedule kind"):
        PingConfig(id="x", provider="codex", mode="specific_time", schedule_kind="monthly").validate()
    with pytest.raises(ValueError, match="message"):
        PingConfig(id="x", provider="codex", message="   ").validate()
    with pytest.raises(ValueError, match="Time of day"):
        PingConfig(id="x", provider="codex", mode="specific_time", schedule_kind="daily", time_of_day="24:00").validate()
    with pytest.raises(ValueError, match="weekday"):
        PingConfig(id="x", provider="codex", mode="specific_time", schedule_kind="weekly", weekdays=()).validate()
    with pytest.raises(ValueError, match="Weekdays"):
        PingConfig(id="x", provider="codex", mode="specific_time", schedule_kind="weekly", weekdays=(7,)).validate()
    with pytest.raises(ValueError, match="One-time"):
        PingConfig(id="x", provider="codex", mode="specific_time", schedule_kind="once", once_at="2026-12-28").validate()
    with pytest.raises(ValueError, match="Invalid one-time"):
        PingConfig(id="x", provider="codex", mode="specific_time", schedule_kind="once", once_at="2026-02-30 08:00").validate()
    with pytest.raises(ValueError, match="Active hours start"):
        PingConfig(id="x", provider="codex", mode="auto_5h", active_hours_enabled=True, active_start="7:00").validate()
    with pytest.raises(ValueError, match="Active hours end"):
        PingConfig(id="x", provider="codex", mode="auto_5h", active_hours_enabled=True, active_end="23:99").validate()


def test_ping_store_crud_multi_ping_and_state_updates(tmp_path):
    store = PingStore(tmp_path / "pings.sqlite")
    # Reading before any save does not create the database file.
    assert store.list_pings() == []
    assert store.get("missing") is None
    assert not store.path.exists()

    p1 = store.save(PingConfig(
        id="",
        provider="codex",
        label="Main weekly",
        mode="auto_weekly",
        color="#ABC",
        delay_seconds=9999,
        weekdays=(5, 1, 1),
    ))
    assert p1.id
    assert p1.color == "#aabbcc"
    assert p1.delay_seconds == 3600
    assert p1.weekdays == (1, 5)
    assert p1.created_at > 0

    p2 = store.save(PingConfig(
        id="",
        provider="codex",
        label="Nightly 5h",
        mode="auto_5h",
        active_hours_enabled=True,
        active_start="07:00",
        active_end="23:00",
        delay_seconds=-10,
        quota_group="",
    ))
    assert p2.delay_seconds == 0
    assert p2.id != p1.id

    p3 = store.save(PingConfig(
        id="",
        provider="antigravity",
        mode="specific_time",
        schedule_kind="weekly",
        weekdays=(0, 3),
        time_of_day="08:00",
        quota_group="Gemini",
    ))

    # WAL mode enabled.
    with sqlite3.connect(store.path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert journal_mode.lower() == "wal"

    assert [p.id for p in store.list_pings()] == [p1.id, p2.id, p3.id]
    assert [p.id for p in store.list_pings(provider="codex")] == [p1.id, p2.id]
    assert store.get(p1.id) == p1

    # Update preserves created_at and updates fields.
    edited = store.save(replace(p1, label="Renamed weekly"))
    assert edited.created_at == p1.created_at
    assert edited.updated_at >= p1.updated_at
    assert edited.label == "Renamed weekly"

    # Pause / resume individually and in bulk.
    paused = store.set_enabled(p1.id, False)
    assert paused is not None and not paused.enabled
    assert [p.id for p in store.list_pings(provider="codex", enabled_only=True)] == [p2.id]
    assert store.set_all_enabled(False, provider="codex") == 2
    assert store.list_pings(provider="codex", enabled_only=True) == []
    assert len(store.list_pings(provider="antigravity", enabled_only=True)) == 1
    assert store.set_all_enabled(True) == 3

    # Running / result / next_run lifecycle.
    running = store.mark_running(p1.id)
    assert running is not None and running.last_status == "running"

    err = store.record_result(
        p1.id,
        status="error",
        detail="timeout",
        pinged_at=1000.0,
        next_run_at=1060.0,
        increment_errors=True,
    )
    assert err is not None
    assert err.last_status == "error"
    assert err.last_detail == "timeout"
    assert err.last_ping_at == 1000.0
    assert err.next_run_at == 1060.0
    assert err.ping_count == 0
    assert err.consecutive_errors == 1

    ok = store.record_result(
        p1.id,
        status="ok",
        detail="pong",
        pinged_at=1200.0,
        next_run_at=None,
        increment_count=True,
        reset_errors=True,
        disable=True,
    )
    assert ok is not None
    assert ok.last_status == "ok"
    assert ok.ping_count == 1
    assert ok.consecutive_errors == 0
    assert ok.next_run_at is None
    assert not ok.enabled

    updated_next = store.update_next_run(p2.id, 5555.0)
    assert updated_next is not None and updated_next.next_run_at == 5555.0
    # Updating to same value is a safe no-op returning the row.
    assert store.update_next_run(p2.id, 5555.0) == updated_next

    assert store.delete(p2.id) is True
    assert store.delete(p2.id) is False
    assert store.get(p2.id) is None


def test_ping_store_uses_config_dir_by_default(tmp_path, monkeypatch):
    cfg = tmp_path / "custom-config"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    store = PingStore()
    assert store.path == cfg / "recharge.sqlite"
    saved = store.save(PingConfig(id="", provider="claude"))
    assert store.get(saved.id) == saved


def test_select_quota_window_handles_disabled_and_groups():
    w_5h = RateWindow(used_percent=20, window_duration_mins=300, resets_at=1000, label="5-hour")
    w_wk = RateWindow(used_percent=10, window_duration_mins=10080, resets_at=5000, label="Weekly")
    w_5h_disabled = RateWindow(used_percent=0, window_duration_mins=300, resets_at=0, label="5-hour", disabled=True)
    quota = _quota(w_5h_disabled, w_wk)

    assert select_quota_window(None, "auto_weekly") is None
    assert select_quota_window(quota, "specific_time") is None
    assert select_quota_window(quota, "auto_5h") is None
    assert select_quota_window(quota, "auto_weekly") == w_wk

    # Group filtering for Antigravity-style multi-pool quotas.
    gem_5h = RateWindow(used_percent=0, window_duration_mins=300, resets_at=0, label="Gemini 5h", group="Gemini")
    gem_wk = RateWindow(used_percent=0, window_duration_mins=10080, resets_at=0, label="Gemini Weekly", group="Gemini")
    claude_5h = RateWindow(used_percent=15, window_duration_mins=300, resets_at=9999, label="Claude/GPT 5h", group="Claude/GPT")
    claude_wk = RateWindow(used_percent=50, window_duration_mins=10080, resets_at=88888, label="Claude/GPT Weekly", group="Claude/GPT")
    multi = _quota(gem_5h, gem_wk, additional=(claude_5h, claude_wk))

    assert select_quota_window(multi, "auto_5h", "gemini") == gem_5h
    assert select_quota_window(multi, "auto_weekly", "Gemini") == gem_wk
    assert select_quota_window(multi, "auto_5h", "claude") == claude_5h
    assert select_quota_window(multi, "auto_weekly", "claude") == claude_wk
    assert select_quota_window(multi, "auto_5h", "nonexistent") is None
    assert select_quota_window(_quota(w_5h, w_wk), "auto_5h") == w_5h


def test_active_hours_daytime_overnight_and_equal():
    # Daytime window 07:00-23:00 UTC.
    assert in_active_hours(_utc(2026, 12, 23, 7, 0), "07:00", "23:00", tz=timezone.utc) is True
    assert in_active_hours(_utc(2026, 12, 23, 22, 59), "07:00", "23:00", tz=timezone.utc) is True
    assert in_active_hours(_utc(2026, 12, 23, 23, 0), "07:00", "23:00", tz=timezone.utc) is False
    assert in_active_hours(_utc(2026, 12, 23, 6, 59), "07:00", "23:00", tz=timezone.utc) is False
    assert next_active_start(_utc(2026, 12, 23, 5, 30), "07:00", "23:00", tz=timezone.utc) == _utc(2026, 12, 23, 7, 0)
    assert next_active_start(_utc(2026, 12, 23, 23, 30), "07:00", "23:00", tz=timezone.utc) == _utc(2026, 12, 24, 7, 0)
    assert next_active_start(_utc(2026, 12, 23, 12, 0), "07:00", "23:00", tz=timezone.utc) == _utc(2026, 12, 23, 12, 0)

    # Overnight wrap window 22:00-06:00 UTC.
    assert in_active_hours(_utc(2026, 12, 23, 22, 0), "22:00", "06:00", tz=timezone.utc) is True
    assert in_active_hours(_utc(2026, 12, 24, 5, 59), "22:00", "06:00", tz=timezone.utc) is True
    assert in_active_hours(_utc(2026, 12, 24, 6, 0), "22:00", "06:00", tz=timezone.utc) is False
    assert in_active_hours(_utc(2026, 12, 23, 14, 0), "22:00", "06:00", tz=timezone.utc) is False
    assert next_active_start(_utc(2026, 12, 23, 14, 0), "22:00", "06:00", tz=timezone.utc) == _utc(2026, 12, 23, 22, 0)

    # Equal start/end means always active.
    assert in_active_hours(_utc(2026, 12, 23, 3, 15), "08:00", "08:00", tz=timezone.utc) is True


def test_next_specific_time_once_daily_weekly():
    # 2026-12-23 is a Wednesday (weekday=2).
    now = _utc(2026, 12, 23, 8, 0)

    daily = PingConfig(id="d", provider="codex", mode="specific_time", schedule_kind="daily", time_of_day="08:00")
    assert next_specific_time(daily, now, tz=timezone.utc) == _utc(2026, 12, 24, 8, 0)
    assert next_specific_time(daily, _utc(2026, 12, 23, 7, 59), tz=timezone.utc) == _utc(2026, 12, 23, 8, 0)

    weekly = PingConfig(id="w", provider="codex", mode="specific_time", schedule_kind="weekly", weekdays=(0, 3), time_of_day="08:00")
    # Wednesday 08:00 -> Thursday 2026-12-24 08:00.
    assert next_specific_time(weekly, now, tz=timezone.utc) == _utc(2026, 12, 24, 8, 0)
    # Thursday 08:00 -> Monday 2026-12-28 08:00.
    assert next_specific_time(weekly, _utc(2026, 12, 24, 8, 0), tz=timezone.utc) == _utc(2026, 12, 28, 8, 0)

    once = PingConfig(id="o", provider="codex", mode="specific_time", schedule_kind="once", once_at="2026-12-28 08:00")
    assert next_specific_time(once, now, tz=timezone.utc) == _utc(2026, 12, 28, 8, 0)
    assert next_specific_time(once, _utc(2026, 12, 28, 8, 0), tz=timezone.utc) is None


def test_evaluate_ping_paused_backoff_and_cooldown():
    now = _utc(2026, 12, 23, 12, 0)

    paused = PingConfig(id="1", provider="codex", enabled=False)
    d = evaluate_ping(paused, now, tz=timezone.utc)
    assert not d.due and d.window_state == "paused" and d.next_run_at is None

    # Exponential backoff: 60s, 120s, 240s, 480s, 900s cap.
    for errs, expected in [(1, 60), (2, 120), (3, 240), (4, 480), (5, 900), (8, 900)]:
        p = PingConfig(id="e", provider="codex", consecutive_errors=errs, last_ping_at=now - 10, last_status="error")
        d = evaluate_ping(p, now, tz=timezone.utc)
        assert not d.due and d.window_state == "backoff"
        assert d.next_run_at == (now - 10) + expected

    # Cooldown prevents double firing after recent success when window still looks unstarted.
    recent = PingConfig(id="r", provider="codex", last_ping_at=now - 30, last_status="ok")
    unstarted = _quota(RateWindow(0, 10080, 0))
    d = evaluate_ping(recent, now, quota=unstarted, tz=timezone.utc, min_cooldown=90)
    assert not d.due and d.window_state == "active" and d.next_run_at == now + 60

    # Cooldown still returns the real active window reset (+ delay) once quota API updates.
    active_wk = _quota(RateWindow(1, 10080, int(now + 4 * 86400)))
    d = evaluate_ping(replace(recent, delay_seconds=15), now, quota=active_wk, tz=timezone.utc, min_cooldown=90)
    assert not d.due and d.window_state == "active" and d.next_run_at == now + 4 * 86400 + 15

    # auto_5h cooldown with active hours shifts the real reset target past quiet hours.
    recent_5h = PingConfig(
        id="r5", provider="claude", mode="auto_5h",
        last_ping_at=_utc(2026, 12, 23, 22, 0) - 30, last_status="started",
        active_hours_enabled=True, active_start="07:00", active_end="23:00", delay_seconds=15,
    )
    active_5h = _quota(RateWindow(2, 300, int(_utc(2026, 12, 24, 2, 0))))
    d = evaluate_ping(recent_5h, _utc(2026, 12, 23, 22, 0), quota=active_5h, tz=timezone.utc, min_cooldown=90)
    assert not d.due and d.window_state == "active" and d.next_run_at == _utc(2026, 12, 24, 7, 0)

    # Manual ping shortly before a future once_at must keep the future schedule.
    future_once = PingConfig(
        id="fo", provider="codex", mode="specific_time", schedule_kind="once",
        once_at="2026-12-23 12:05", last_ping_at=now - 30, last_status="ok",
    )
    d = evaluate_ping(future_once, now, tz=timezone.utc, min_cooldown=90)
    assert not d.due and d.window_state == "scheduled" and d.next_run_at == _utc(2026, 12, 23, 12, 5)


def test_evaluate_ping_auto_windows_active_hours_and_interval_fallback():
    now = _utc(2026, 12, 23, 12, 0)
    ping_wk = PingConfig(id="w", provider="codex", mode="auto_weekly", delay_seconds=15)

    # Unstarted window -> due immediately.
    d = evaluate_ping(ping_wk, now, quota=_quota(RateWindow(0, 10080, 0)), tz=timezone.utc)
    assert d.due and d.window_state == "unstarted"

    # Active window -> wait until reset + delay.
    d = evaluate_ping(ping_wk, now, quota=_quota(RateWindow(20, 10080, int(now + 3600))), tz=timezone.utc)
    assert not d.due and d.window_state == "active" and d.next_run_at == now + 3615

    # Expired window still within delay -> wait.
    d = evaluate_ping(ping_wk, now, quota=_quota(RateWindow(100, 10080, int(now - 5))), tz=timezone.utc)
    assert not d.due and d.window_state == "expired" and d.next_run_at == now + 10

    # Expired window past delay -> due.
    d = evaluate_ping(ping_wk, now, quota=_quota(RateWindow(100, 10080, int(now - 20))), tz=timezone.utc)
    assert d.due and d.window_state == "expired"

    # auto_5h active hours shift target and hold firing overnight.
    ping_5h = PingConfig(
        id="5h", provider="claude", mode="auto_5h",
        active_hours_enabled=True, active_start="07:00", active_end="23:00", delay_seconds=15,
    )
    night = _utc(2026, 12, 23, 2, 0)
    d = evaluate_ping(ping_5h, night, quota=_quota(RateWindow(0, 300, 0)), tz=timezone.utc)
    assert not d.due and d.next_run_at == _utc(2026, 12, 23, 7, 0)

    evening = _utc(2026, 12, 23, 22, 0)
    reset_at_2am = int(_utc(2026, 12, 24, 2, 0))
    d = evaluate_ping(ping_5h, evening, quota=_quota(RateWindow(10, 300, reset_at_2am)), tz=timezone.utc)
    assert not d.due and d.window_state == "active" and d.next_run_at == _utc(2026, 12, 24, 7, 0)

    # Non-quota provider falls back to fixed interval.
    gem_wk = PingConfig(id="g", provider="gemini", mode="auto_weekly", delay_seconds=15)
    d = evaluate_ping(gem_wk, now, quota=_quota(RateWindow(10, 10080, int(now + 99999))), tz=timezone.utc)
    assert d.due and d.window_state == "interval"

    gem_recent = replace(gem_wk, last_ping_at=now - 3600, last_status="ok")
    d = evaluate_ping(gem_recent, now, tz=timezone.utc)
    assert not d.due and d.window_state == "interval"
    assert d.next_run_at == (now - 3600) + 7 * 86400 + 15

    opencode_5h = PingConfig(id="o", provider="opencode", mode="auto_5h", delay_seconds=10, last_ping_at=now - (5 * 3600 + 20), last_status="ok")
    d = evaluate_ping(opencode_5h, now, tz=timezone.utc)
    assert d.due and d.window_state == "interval"


def test_evaluate_ping_specific_time_once_daily_and_weekly():
    # Wednesday 2026-12-23.
    once = PingConfig(id="o", provider="codex", mode="specific_time", schedule_kind="once", once_at="2026-12-23 08:00")
    assert not evaluate_ping(once, _utc(2026, 12, 23, 7, 50), tz=timezone.utc).due
    assert evaluate_ping(once, _utc(2026, 12, 23, 7, 50), tz=timezone.utc).next_run_at == _utc(2026, 12, 23, 8, 0)
    due = evaluate_ping(once, _utc(2026, 12, 23, 8, 5), tz=timezone.utc)
    assert due.due and due.window_state == "scheduled" and due.next_run_at is None
    active_once_quota = _quota(RateWindow(10, 10080, int(_utc(2026, 12, 25, 0, 0))))
    skipped_once = evaluate_ping(once, _utc(2026, 12, 23, 8, 5), quota=active_once_quota, tz=timezone.utc)
    assert (
        not skipped_once.due
        and skipped_once.window_state == "active"
        and skipped_once.next_run_at is None
        and skipped_once.reason == "Quota timer already active"
    )
    forced_once = evaluate_ping(replace(once, skip_if_active=False), _utc(2026, 12, 23, 8, 5), quota=active_once_quota, tz=timezone.utc)
    assert forced_once.due and forced_once.window_state == "scheduled" and forced_once.next_run_at is None
    done = evaluate_ping(replace(once, last_ping_at=_utc(2026, 12, 23, 8, 5), last_status="ok"), _utc(2026, 12, 23, 8, 10), tz=timezone.utc)
    assert not done.due and done.window_state == "completed" and done.next_run_at is None
    missed = evaluate_ping(once, _utc(2026, 12, 23, 9, 0), tz=timezone.utc, missed_grace_seconds=1800)
    assert not missed.due and missed.window_state == "completed"

    weekly = PingConfig(
        id="w", provider="antigravity", mode="specific_time",
        schedule_kind="weekly", weekdays=(2,), time_of_day="08:00",
        skip_if_active=True, quota_group="Gemini",
    )
    active_gemini = _quota(RateWindow(10, 10080, int(_utc(2026, 12, 25, 0, 0)), label="Gemini Weekly", group="Gemini"))
    active_claude = _quota(RateWindow(10, 10080, int(_utc(2026, 12, 25, 0, 0)), label="Claude/GPT Weekly", group="Claude/GPT"))

    # Skipped when matching group quota window is already active.
    skipped = evaluate_ping(weekly, _utc(2026, 12, 23, 8, 10), quota=active_gemini, tz=timezone.utc)
    assert not skipped.due and skipped.window_state == "active" and skipped.next_run_at == _utc(2026, 12, 30, 8, 0)

    # Fires when only another group's window is active.
    fire = evaluate_ping(weekly, _utc(2026, 12, 23, 8, 10), quota=active_claude, tz=timezone.utc)
    assert fire.due and fire.window_state == "scheduled" and fire.next_run_at == _utc(2026, 12, 30, 8, 0)

    # Fires if skip_if_active is disabled even with active Gemini window.
    forced = evaluate_ping(replace(weekly, skip_if_active=False), _utc(2026, 12, 23, 8, 10), quota=active_gemini, tz=timezone.utc)
    assert forced.due and forced.window_state == "scheduled"

    # Already pinged after prev_slot -> waits for next week.
    already = evaluate_ping(replace(weekly, last_ping_at=_utc(2026, 12, 23, 8, 1), last_status="ok"), _utc(2026, 12, 23, 8, 10), tz=timezone.utc)
    assert not already.due and already.next_run_at == _utc(2026, 12, 30, 8, 0)

    # Outside missed grace -> waits for next week.
    late = evaluate_ping(weekly, _utc(2026, 12, 23, 9, 0), tz=timezone.utc, missed_grace_seconds=1800)
    assert not late.due and late.next_run_at == _utc(2026, 12, 30, 8, 0)


def test_format_countdown():
    assert format_countdown(None) == ""
    assert format_countdown(-5) == "now"
    assert format_countdown(0) == "now"
    assert format_countdown(45) == "45s"
    assert format_countdown(12 * 60 + 30) == "12m"
    assert format_countdown(4 * 3600 + 15 * 60) == "4h 15m"
    assert format_countdown(4 * 3600) == "4h"
    assert format_countdown(4 * 86400 + 11 * 3600) == "4d 11h"
    assert format_countdown(4 * 86400) == "4d"


def test_ping_config_display_name_includes_antigravity_quota_group():
    grouped = PingConfig(id="g", provider="antigravity", mode="auto_weekly", quota_group="Gemini")
    assert grouped.display_name() == "Antigravity (Gemini) · Weekly"

    grouped_spaced = PingConfig(id="g2", provider="antigravity", mode="auto_5h", quota_group=" Claude/GPT ")
    assert grouped_spaced.display_name() == "Antigravity (Claude/GPT) · 5h"

    labelled = PingConfig(id="g3", provider="antigravity", mode="auto_weekly", quota_group="Gemini", label="My Gemini ping")
    assert labelled.display_name() == "My Gemini ping"

    ungrouped = PingConfig(id="g4", provider="antigravity", mode="auto_weekly")
    assert ungrouped.display_name() == "Antigravity · Weekly"

    other_provider = PingConfig(id="g5", provider="codex", mode="auto_weekly", quota_group="Gemini")
    assert other_provider.display_name() == "Codex · Weekly"


def test_ping_config_validate_checks_antigravity_quota_group_model_pool():
    PingConfig(id="1", provider="antigravity", quota_group="Gemini", model="gemini-4-hydrogen-low").validate()
    PingConfig(id="2", provider="antigravity", quota_group="Claude/GPT", model="claude-sonnet-5-5-low").validate()
    PingConfig(id="3", provider="antigravity", quota_group="Claude/GPT", model="gpt-oss-120b").validate()
    PingConfig(id="4", provider="antigravity", quota_group="Gemini", model="custom-internal-model").validate()
    PingConfig(id="5", provider="antigravity", quota_group="", model="claude-sonnet-5-5-low").validate()
    PingConfig(id="6", provider="antigravity", quota_group="Gemini", model="").validate()

    with pytest.raises(ValueError, match="Claude/GPT quota pool.*Gemini"):
        PingConfig(id="bad1", provider="antigravity", quota_group="Gemini", model="claude-sonnet-5-5-low").validate()
    with pytest.raises(ValueError, match="Gemini quota pool.*Claude/GPT"):
        PingConfig(id="bad2", provider="antigravity", quota_group="Claude/GPT", model="gemini-4-hydrogen-low").validate()
