"""Tests for advanced message-delivery budgets, quiet hours, reserve, and priority (Review item 8.1)."""

from __future__ import annotations

from contextlib import closing
import datetime as dt
from pathlib import Path
import time

import pytest

from recharge_ai_task import followup_queue, quota, watch
from recharge_ai_task.config import AppConfig
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.pty_backend import StopEvent
from recharge_ai_task.scheduler import (
    BlockReason,
    BudgetDecision,
    BudgetPolicy,
    ConcurrencyPolicy,
    ExecutionContext,
    QuietHoursWindow,
    count_delivered_messages,
    evaluate_budget,
    evaluate_execution_gate,
    quota_remaining_percent,
    record_budget_event,
    sort_targets_by_priority,
)
from recharge_ai_task.storage import SCHEMA_VERSION, open_recharge_db
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target


def _target(
    tid: str,
    *,
    provider: str = "codex",
    project_name: str = "proj-a",
    send_prompt: bool = True,
    send_goal: bool = False,
) -> Target:
    return Target(
        kind="thread" if provider == "codex" else "session",
        id=tid,
        title=f"Chat {tid}",
        provider=provider,
        project_name=project_name,
        cwd="/tmp/repo",
        endpoint=f"/tmp/{tid}.jsonl",
        send_prompt=send_prompt,
        send_goal=send_goal,
    )


def _utc_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return dt.datetime(year, month, day, hour, minute, tzinfo=dt.timezone.utc).timestamp()


def test_schema_v5_creates_budget_events_table(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    with closing(open_recharge_db()) as conn:
        assert SCHEMA_VERSION >= 5
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        assert "0006_budget_events" in migrations
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "budget_events" in tables


def test_quiet_hours_daytime_overnight_and_timezone() -> None:
    daytime = QuietHoursWindow(start_hour=9, end_hour=17, timezone="UTC")
    assert daytime.is_quiet(_utc_ts(2026, 6, 1, 8, 59)) is False
    assert daytime.is_quiet(_utc_ts(2026, 6, 1, 9, 0)) is True
    assert daytime.is_quiet(_utc_ts(2026, 6, 1, 16, 59)) is True
    assert daytime.is_quiet(_utc_ts(2026, 6, 1, 17, 0)) is False
    assert daytime.next_active_at(_utc_ts(2026, 6, 1, 11, 30)) == _utc_ts(2026, 6, 1, 17, 0)

    overnight = QuietHoursWindow(start_hour=22, end_hour=7, timezone="UTC")
    assert overnight.is_quiet(_utc_ts(2026, 6, 1, 21, 59)) is False
    assert overnight.is_quiet(_utc_ts(2026, 6, 1, 22, 0)) is True
    assert overnight.is_quiet(_utc_ts(2026, 6, 2, 0, 15)) is True
    assert overnight.is_quiet(_utc_ts(2026, 6, 2, 6, 59)) is True
    assert overnight.is_quiet(_utc_ts(2026, 6, 2, 7, 0)) is False
    assert overnight.next_active_at(_utc_ts(2026, 6, 1, 23, 15)) == _utc_ts(2026, 6, 2, 7, 0)
    assert overnight.next_active_at(_utc_ts(2026, 6, 2, 3, 45)) == _utc_ts(2026, 6, 2, 7, 0)

    disabled = QuietHoursWindow(start_hour=10, end_hour=10, timezone="UTC")
    assert disabled.is_quiet(_utc_ts(2026, 6, 1, 10, 0)) is False

    # 2026-06-01 20:00 UTC == 2026-06-01 23:00 Europe/Helsinki (UTC+3).
    helsinki = QuietHoursWindow(start_hour=22, end_hour=7, timezone="Europe/Helsinki")
    assert helsinki.is_quiet(_utc_ts(2026, 6, 1, 20, 0)) is True
    assert helsinki.next_active_at(_utc_ts(2026, 6, 1, 20, 0)) == _utc_ts(2026, 6, 2, 4, 0)

    local_win = QuietHoursWindow(start_hour=23, end_hour=6, timezone="local")
    assert local_win.timezone == "local"

    with pytest.raises(ValueError, match="start_hour"):
        QuietHoursWindow(start_hour=24, end_hour=7)
    with pytest.raises(ValueError, match="Unknown timezone"):
        QuietHoursWindow(start_hour=22, end_hour=7, timezone="Mars/Olympus")


def test_budget_policy_validation_and_app_config_roundtrip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    assert BudgetPolicy().is_default is True

    policy = BudgetPolicy(
        per_reset_messages=3,
        daily_messages=10,
        weekly_messages=40,
        per_project_daily_messages=(("alpha", 2), ("beta", 5)),
        quota_reserve_percent=15.0,
        quiet_hours=QuietHoursWindow(22, 7, "UTC"),
        max_retries=2,
        max_concurrency=9,  # clamped to 4
        target_priorities=(("codex:thread:high", 10), ("codex:thread:low", -5)),
    )
    assert policy.is_default is False
    assert policy.max_concurrency == 4

    AppConfig(budget_policy=policy.to_dict()).save()
    loaded = AppConfig.load().effective_budget_policy()
    assert loaded == policy
    assert loaded.project_daily_limit("alpha") == 2
    assert loaded.project_daily_limit("unknown") is None

    with pytest.raises(ValueError, match="daily_messages"):
        BudgetPolicy(daily_messages=-1)
    with pytest.raises(ValueError, match="quota_reserve_percent"):
        BudgetPolicy(quota_reserve_percent=101.0)
    with pytest.raises(ValueError, match="max_retries"):
        BudgetPolicy(max_retries=True)  # type: ignore[arg-type]


def test_per_reset_daily_weekly_and_project_message_limits(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    now = 1_760_000_000.0
    t_alpha = _target("a1", project_name="alpha")
    t_beta = _target("b1", project_name="beta")

    # 1 old event (3 days ago, inside 7d weekly window, outside 24h daily window).
    record_budget_event(target=t_alpha, reset_cycle="cycle-old", created_at=now - 3 * 86400.0)
    # 2 recent events today for alpha in cycle-1.
    record_budget_event(target=t_alpha, reset_cycle="cycle-1", created_at=now - 600.0)
    record_budget_event(target=t_alpha, reset_cycle="cycle-1", created_at=now - 300.0)

    assert count_delivered_messages(since=now - 86400.0) == 2
    assert count_delivered_messages(since=now - 7 * 86400.0) == 3
    assert count_delivered_messages(since=0.0, provider="codex", reset_cycle="cycle-1") == 2
    assert count_delivered_messages(since=now - 86400.0, project_name="alpha") == 2
    assert count_delivered_messages(since=now - 86400.0, project_name="beta") == 0

    d_reset = evaluate_budget(
        BudgetPolicy(per_reset_messages=2),
        target=t_beta,
        reset_cycle="cycle-1",
        now=now,
    )
    assert d_reset.allowed is False and d_reset.reason == "per_reset_limit"

    d_daily = evaluate_budget(
        BudgetPolicy(daily_messages=2),
        target=t_beta,
        now=now,
    )
    assert d_daily.allowed is False and d_daily.reason == "daily_limit"

    d_weekly = evaluate_budget(
        BudgetPolicy(weekly_messages=3),
        target=t_beta,
        now=now,
    )
    assert d_weekly.allowed is False and d_weekly.reason == "weekly_limit"

    d_proj_alpha = evaluate_budget(
        BudgetPolicy(per_project_daily_messages=(("alpha", 2), ("beta", 2))),
        target=t_alpha,
        now=now,
    )
    assert d_proj_alpha.allowed is False and d_proj_alpha.reason == "project_daily_limit"
    d_proj_beta = evaluate_budget(
        BudgetPolicy(per_project_daily_messages=(("alpha", 2), ("beta", 2))),
        target=t_beta,
        now=now,
    )
    assert d_proj_beta.allowed is True


def test_quota_reserve_max_retries_and_priority_sort() -> None:
    t_low = _target("low")
    t_def_a = _target("def-a")
    t_def_b = _target("def-b")
    t_high = _target("high")
    policy = BudgetPolicy(
        quota_reserve_percent=20.0,
        max_retries=2,
        target_priorities=((t_high.key, 10), (t_low.key, -5)),
    )

    assert evaluate_budget(policy, target=t_high, quota_remaining_percent=15.0).reason == "quota_reserve"
    assert evaluate_budget(policy, target=t_high, quota_remaining_percent=20.0).reason == "quota_reserve"
    assert evaluate_budget(policy, target=t_high, quota_remaining_percent=25.0).allowed is True

    q_low = quota.Quota("test", quota.RateWindow(85, 300, 9999), None, False)
    assert quota_remaining_percent(q_low) == 15.0
    q_high = quota.Quota("test", quota.RateWindow(75, 300, 9999), quota.RateWindow(90, 10080, 99999), False)
    assert quota_remaining_percent(q_high) == 10.0

    assert evaluate_budget(policy, target=t_high, attempt_count=1).allowed is True
    retry_block = evaluate_budget(policy, target=t_high, attempt_count=2)
    assert retry_block.allowed is False and retry_block.reason == "max_retries"

    ordered = sort_targets_by_priority([t_low, t_def_a, t_high, t_def_b], policy)
    assert [t.id for t in ordered] == ["high", "def-a", "def-b", "low"]


def test_execution_gate_enforces_budget_and_manual_override() -> None:
    target = _target("gate-1")
    for reason, expected in (
        ("quiet_hours", BlockReason.QUIET_HOURS),
        ("quota_reserve", BlockReason.QUOTA_RESERVE),
        ("daily_limit", BlockReason.BUDGET_EXCEEDED),
    ):
        decision = BudgetDecision(allowed=False, reason=reason, detail=f"blocked: {reason}")
        auto_gate = evaluate_execution_gate(ExecutionContext(target=target, budget_decision=decision))
        assert auto_gate.allowed is False
        assert auto_gate.primary_reason is expected

        manual_gate = evaluate_execution_gate(
            ExecutionContext(target=target, manual=True, budget_decision=decision)
        )
        assert manual_gate.allowed is True


def test_watch_integration_priority_quiet_hours_and_quota_reserve(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    t_low = _target("low")
    t_high = _target("high")
    monkeypatch.setattr(watch, "discover_codex", lambda _path: "codex")
    monkeypatch.setattr(watch, "quota_stopped_targets", lambda *_a, **_kw: (set(), []))
    monkeypatch.setattr(followup_queue, "push_ready_native_followups", lambda *_a, **_kw: [])

    # 1. Priority order with per_reset_messages=1 delivers only "high".
    sent: list[str] = []
    snaps = iter([
        quota.Quota("test", quota.RateWindow(100, 300, 9999), None, True),
        quota.Quota("test", quota.RateWindow(10, 300, 19999), None, False),
    ])
    monkeypatch.setattr(watch, "fetch_quota", lambda *_a, **_kw: next(snaps))
    stop = StopEvent()
    state = watch.WatchState()

    def fake_send(targets, _msg, **_kw):
        sent.append(targets[0].id)
        return [DeliveryResult(targets[0], True, "ok", outcome=DeliveryOutcome.ACCEPTED, completed_actions=("prompt",))]

    monkeypatch.setattr(watch, "send_signals", fake_send)

    def checkpoint_once(saved: watch.WatchState) -> None:
        if t_high.key in saved.delivered:
            stop.set()

    cfg = watch.WatchConfig(
        provider="codex",
        grace_seconds=0,
        poll_seconds=1,
        desktop_targets=(t_low, t_high),
        state=state,
        checkpoint=checkpoint_once,
        concurrency_policy=ConcurrencyPolicy(native_ipc=1, headless=1),
        budget_policy=BudgetPolicy(
            per_reset_messages=1,
            target_priorities=((t_high.key, 10), (t_low.key, 1)),
        ),
    )
    assert watch.run_desktop_watch(cfg, stop) == 0
    assert sent == ["high"]
    assert t_low.key not in state.delivered
    assert count_delivered_messages(since=0.0, provider="codex") == 1

    # 2. Quiet hours withholds automatic delivery.
    sent.clear()
    now_hour = dt.datetime.fromtimestamp(time.time(), tz=dt.timezone.utc).hour
    qh = QuietHoursWindow(start_hour=now_hour, end_hour=(now_hour + 1) % 24, timezone="UTC")
    snaps_qh = iter([
        quota.Quota("test", quota.RateWindow(100, 300, 9999), None, True),
        quota.Quota("test", quota.RateWindow(10, 300, 19999), None, False),
    ])
    monkeypatch.setattr(watch, "fetch_quota", lambda *_a, **_kw: next(snaps_qh))
    stop_qh = StopEvent()
    state_qh = watch.WatchState()

    def stop_on_retry_pending(saved: watch.WatchState) -> None:
        if saved.progress.get("phase") == "retry_pending":
            stop_qh.set()

    cfg_qh = watch.WatchConfig(
        provider="codex",
        grace_seconds=0,
        poll_seconds=1,
        desktop_targets=(t_high,),
        state=state_qh,
        checkpoint=stop_on_retry_pending,
        budget_policy=BudgetPolicy(quiet_hours=qh),
    )
    assert watch.run_desktop_watch(cfg_qh, stop_qh) == 0
    assert sent == []
    assert t_high.key not in state_qh.delivered

    # 3. Quota reserve threshold withholds when remaining quota <= reserve.
    snaps_res = iter([
        quota.Quota("test", quota.RateWindow(100, 300, 9999), None, True),
        quota.Quota("test", quota.RateWindow(85, 300, 19999), None, False),  # 15% remaining
    ])
    monkeypatch.setattr(watch, "fetch_quota", lambda *_a, **_kw: next(snaps_res))
    stop_res = StopEvent()
    state_res = watch.WatchState()

    def stop_on_res_pending(saved: watch.WatchState) -> None:
        if saved.progress.get("phase") == "retry_pending":
            stop_res.set()

    cfg_res = watch.WatchConfig(
        provider="codex",
        grace_seconds=0,
        poll_seconds=1,
        desktop_targets=(t_high,),
        state=state_res,
        checkpoint=stop_on_res_pending,
        budget_policy=BudgetPolicy(quota_reserve_percent=20.0),
    )
    assert watch.run_desktop_watch(cfg_res, stop_res) == 0
    assert sent == []
    assert t_high.key not in state_res.delivered
