"""Unit tests for canonical TaskStatus enum and status normalization."""
from __future__ import annotations

import pytest

from recharge_ai_task.config import AppConfig
from recharge_ai_task.domain import (
    ACTIVE_TASK_STATUSES,
    GOAL_PROTECTED_STATUSES,
    GOAL_STOPPED_STATUSES,
    TaskStatus,
    parse_task_status,
    parse_task_statuses,
    status_label,
)
from recharge_ai_task.recipient_readiness import recipient_readiness, target_health
from recharge_ai_task.recovery_rules import (
    GOAL_ERROR_STATUSES,
    GOAL_PROTECTED,
    activation_verified,
    goal_allowed,
    task_allowed,
    valid_status,
)
from recharge_ai_task.status_display import (
    continuation_allowed,
    message_delivery_rule,
    status_level,
)
from recharge_ai_task.targets import Target


def test_task_status_round_trips_labels_and_string_value():
    for member in TaskStatus:
        assert isinstance(member, str)
        assert str(member) == member.value
        assert parse_task_status(member) is member
        label = status_label(member)
        assert isinstance(label, str) and label
        assert parse_task_status(label) is member


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Active", TaskStatus.ACTIVE),
        ("active", TaskStatus.ACTIVE),
        ("Running", TaskStatus.RUNNING),
        ("  running  ", TaskStatus.RUNNING),
        ("Turn in progress", TaskStatus.RUNNING),
        ("CASCADE_RUN_STATUS_RUNNING", TaskStatus.RUNNING),
        ("CASCADE_RUN_STATUS_IDLE", TaskStatus.IDLE),
        ("CASCADE_RUN_STATUS_CANCELLING", TaskStatus.STOPPING),
        ("canceling", TaskStatus.STOPPING),
        ("Stopping", TaskStatus.STOPPING),
        ("waitingOnApproval", TaskStatus.WAITING_FOR_APPROVAL),
        ("Waiting for approval", TaskStatus.WAITING_FOR_APPROVAL),
        ("Approval needed", TaskStatus.WAITING_FOR_APPROVAL),
        ("waitingOnUserInput", TaskStatus.WAITING_FOR_INPUT),
        ("Waiting for input", TaskStatus.WAITING_FOR_INPUT),
        ("Reply needed", TaskStatus.WAITING_FOR_INPUT),
        ("idle", TaskStatus.IDLE),
        ("No active turn", TaskStatus.IDLE),
        ("saved", TaskStatus.SAVED),
        ("Saved session", TaskStatus.SAVED),
        ("notLoaded", TaskStatus.NOT_LOADED),
        ("not-loaded", TaskStatus.NOT_LOADED),
        ("Chat not loaded", TaskStatus.NOT_LOADED),
        ("Queued", TaskStatus.QUEUED),
        ("starting", TaskStatus.STARTING),
        ("Needs attention", TaskStatus.NEEDS_ATTENTION),
        ("paused", TaskStatus.PAUSED),
        ("Stopped by quota", TaskStatus.STOPPED_BY_QUOTA),
        ("Usage limited", TaskStatus.STOPPED_BY_QUOTA),
        ("usageLimited", TaskStatus.STOPPED_BY_QUOTA),
        ("usage_limited", TaskStatus.STOPPED_BY_QUOTA),
        ("Budget limited", TaskStatus.BUDGET_LIMITED),
        ("budgetLimited", TaskStatus.BUDGET_LIMITED),
        ("budget_limited", TaskStatus.BUDGET_LIMITED),
        ("blocked", TaskStatus.BLOCKED),
        ("complete", TaskStatus.COMPLETED),
        ("completed", TaskStatus.COMPLETED),
        ("Complete", TaskStatus.COMPLETED),
        ("canceled", TaskStatus.CANCELLED),
        ("cancelled", TaskStatus.CANCELLED),
        ("interrupted", TaskStatus.INTERRUPTED),
        ("No goal", TaskStatus.NO_GOAL),
        ("no_goal", TaskStatus.NO_GOAL),
        ("error", TaskStatus.ERROR),
        ("systemError", TaskStatus.ERROR),
        ("Turn error", TaskStatus.ERROR),
        ("Desktop unavailable", TaskStatus.DESKTOP_UNAVAILABLE),
        ("unavailable", TaskStatus.UNAVAILABLE),
        ("Status unavailable", TaskStatus.UNAVAILABLE),
        ("unknown", TaskStatus.UNKNOWN),
    ],
)
def test_parse_task_status_normalizes_aliases(raw, expected):
    assert parse_task_status(raw) is expected


def test_parse_task_status_distinguishes_active_and_running():
    assert TaskStatus.ACTIVE is not TaskStatus.RUNNING
    assert status_label(TaskStatus.ACTIVE) == "Active"
    assert status_label(TaskStatus.RUNNING) == "Running"
    assert TaskStatus.ACTIVE in ACTIVE_TASK_STATUSES
    assert TaskStatus.RUNNING in ACTIVE_TASK_STATUSES


@pytest.mark.parametrize("raw", [None, "", "   ", "___", 42])
def test_parse_task_status_treats_missing_or_invalid_as_unavailable(raw):
    assert parse_task_status(raw) is TaskStatus.UNAVAILABLE


def test_parse_task_status_handles_unknown_and_compound_values():
    assert parse_task_status("futureStatus") is TaskStatus.UNKNOWN
    assert parse_task_status("Waiting for approval / Waiting for input") is TaskStatus.UNKNOWN
    assert parse_task_statuses("Waiting for approval / Waiting for input") == (
        TaskStatus.WAITING_FOR_APPROVAL,
        TaskStatus.WAITING_FOR_INPUT,
    )
    assert parse_task_statuses("Waiting for approval / futureStatus") == (
        TaskStatus.WAITING_FOR_APPROVAL,
        TaskStatus.UNKNOWN,
    )
    assert parse_task_statuses(None) == (TaskStatus.UNAVAILABLE,)
    assert parse_task_statuses("") == (TaskStatus.UNAVAILABLE,)


def test_status_label_preserves_ui_strings_and_normalizes_aliases():
    assert status_label("Usage limited") == "Stopped by quota"
    assert status_label("usage_limited") == "Stopped by quota"
    assert status_label("completed") == "Complete"
    assert status_label("complete") == "Complete"
    assert status_label("canceled") == "Cancelled"
    assert status_label("cancelled") == "Cancelled"
    assert status_label("waitingOnApproval / waitingOnUserInput") == "Waiting for approval / Waiting for input"
    assert status_label("futureStatus") == "futureStatus"
    assert status_label("Other / new statuses") == "Other / new statuses"
    assert status_label("unknown") == "Unknown"
    assert status_label("") == "Unavailable"


def test_recovery_rules_accept_enums_display_labels_and_raw_strings():
    assert GOAL_ERROR_STATUSES == {"error", "systemError"}
    assert GOAL_PROTECTED == {"blocked", "budgetLimited", "budget_limited", "complete"}
    assert GOAL_PROTECTED_STATUSES == {
        TaskStatus.BLOCKED,
        TaskStatus.BUDGET_LIMITED,
        TaskStatus.COMPLETED,
    }
    assert GOAL_STOPPED_STATUSES == {
        TaskStatus.PAUSED,
        TaskStatus.BLOCKED,
        TaskStatus.STOPPED_BY_QUOTA,
        TaskStatus.BUDGET_LIMITED,
    }

    for protected in ("blocked", "Blocked", "budgetLimited", "budget_limited", "Budget limited", "complete", "completed", "Complete", TaskStatus.COMPLETED):
        assert not goal_allowed(protected)
        assert not goal_allowed(protected, manual=True)

    assert not goal_allowed("paused")
    assert not goal_allowed("Paused")
    assert not goal_allowed(TaskStatus.PAUSED)
    assert goal_allowed("paused", manual=True)
    assert goal_allowed("Paused", manual=True)
    assert goal_allowed("Stopped by quota")
    assert goal_allowed("usageLimited")
    assert goal_allowed("futureStatus")
    assert not goal_allowed("")
    assert not goal_allowed(None)

    for busy in ("active", "Active", "Running", "Waiting for approval", "Waiting for input", "Waiting for approval / Waiting for input", "Stopping", TaskStatus.RUNNING):
        assert not task_allowed(busy)
        assert task_allowed(busy, manual=True)

    assert task_allowed("Idle")
    assert task_allowed("futureStatus")
    assert not task_allowed("   ")
    assert not task_allowed(None)

    for stopped in ("paused", "Paused", "blocked", "usageLimited", "usage_limited", "Stopped by quota", "budgetLimited", "budget_limited"):
        assert not activation_verified(stopped)
    assert activation_verified("active")
    assert activation_verified("Active")
    assert activation_verified("futureStatus")
    assert not activation_verified("")
    assert valid_status(TaskStatus.IDLE)


def _codex_target(tmp_path, *, task_status="Idle", goal_status="Stopped by quota", send_prompt=True, send_goal=False):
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
        task_status=task_status,
        goal_status=goal_status,
        send_prompt=send_prompt,
        send_goal=send_goal,
    )


def _antigravity_target(tmp_path, *, task_status="Idle", goal_status="Stopped by quota", send_prompt=True, send_goal=False):
    transcript = tmp_path / "chat.db"
    transcript.touch()
    return Target(
        "session",
        "session-1",
        "AGY Demo",
        instance=str(tmp_path),
        endpoint=str(transcript),
        cwd=str(tmp_path),
        provider="antigravity",
        task_status=task_status,
        goal_status=goal_status,
        send_prompt=send_prompt,
        send_goal=send_goal,
    )


def test_recipient_readiness_codex_classification(tmp_path):
    cfg = AppConfig()
    for unreadable in ("Not loaded", "Unavailable", "Desktop unavailable", "Saved", "futureStatus"):
        readiness = recipient_readiness(_codex_target(tmp_path, task_status=unreadable), cfg, {}, "Continue")
        assert readiness.actions[0].state == "uncertain"
        assert readiness.actions[0].issue == "task_status"

    for unreadable_goal in ("Unavailable", "futureGoal"):
        readiness = recipient_readiness(_codex_target(tmp_path, goal_status=unreadable_goal), cfg, {}, "Continue")
        assert readiness.actions[0].state == "uncertain"
        assert readiness.actions[0].issue == "goal_status"

    for goal in ("Complete", "completed", "Blocked", "budget_limited", "Paused"):
        auto = recipient_readiness(_codex_target(tmp_path, goal_status=goal), cfg, {}, "Continue", manual=False)
        manual = recipient_readiness(_codex_target(tmp_path, goal_status=goal), cfg, {}, "Continue", manual=True)
        assert auto.actions[0].state == "passive"
        assert manual.actions[0].state == "ready"

    ready = recipient_readiness(_codex_target(tmp_path, task_status="systemError", goal_status="Usage limited"), cfg, {}, "Continue")
    assert ready.actions[0].state == "ready"

    compound = recipient_readiness(
        _codex_target(tmp_path, task_status="Waiting for approval / Waiting for input", goal_status="Active"),
        cfg, {}, "Continue", manual=False,
    )
    assert compound.actions[0].state == "passive"
    assert compound.actions[0].issue == "task_status"

    goal_active = _codex_target(tmp_path, task_status="Running", goal_status="Active", send_prompt=False, send_goal=True)
    readiness = recipient_readiness(goal_active, cfg, {}, "Continue")
    assert target_health(goal_active, readiness) is True


def test_recipient_readiness_antigravity_and_goal_gates(tmp_path):
    cfg = AppConfig()
    paused = recipient_readiness(_antigravity_target(tmp_path, goal_status="paused"), cfg, {}, "Continue", manual=False)
    assert paused.actions[0].state == "passive"
    assert paused.actions[0].issue == "goal_status"

    stopping = recipient_readiness(_antigravity_target(tmp_path, task_status="Stopping"), cfg, {}, "Continue", manual=False)
    assert stopping.actions[0].state == "passive"
    assert stopping.actions[0].issue == "task_status"

    manual_ok = recipient_readiness(_antigravity_target(tmp_path, task_status="Stopping", goal_status="completed"), cfg, {}, "Continue", manual=True)
    assert manual_ok.actions[0].state == "ready"

    goal_paused = recipient_readiness(
        _codex_target(tmp_path, goal_status="paused", send_prompt=False, send_goal=True),
        cfg, {}, "Continue", manual=False,
    )
    assert "intentional pauses" in goal_paused.actions[0].reason

    goal_active = recipient_readiness(
        _codex_target(tmp_path, goal_status="active", send_prompt=False, send_goal=True),
        cfg, {}, "Continue", manual=False,
    )
    assert goal_active.actions[0].reason == "Already active — no Goal activation needed"


def test_status_display_uses_normalized_statuses():
    assert status_level("usage_limited", goal=True) == "warning"
    assert status_level("Usage limited", goal=True) == "warning"
    assert message_delivery_rule("Turn in progress") == ("Skip active turn", "error")
    assert message_delivery_rule("Chat not loaded") == ("Load & verify", "warning")
    assert continuation_allowed("Waiting for approval / Waiting for input") is False
    assert continuation_allowed("Waiting for approval / Waiting for input", manual=True) is True
    assert continuation_allowed("Usage limited", goal=True) is True
    assert continuation_allowed("No goal", goal=True) is False
