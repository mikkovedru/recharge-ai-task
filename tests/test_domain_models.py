"""Unit tests for SessionIdentity, SessionSnapshot, and RecoveryPolicy separation."""
from __future__ import annotations

from dataclasses import fields, replace

import pytest

from recharge_ai_task.domain import (
    RecoveryPolicy,
    SessionIdentity,
    SessionSnapshot,
    TaskStatus,
)
from recharge_ai_task.targets import Target


_PREFERENCE_FIELDS = {
    "send_prompt",
    "send_goal",
    "custom_prompt",
    "custom_prompt_once",
    "prompt_limit",
    "goal_limit",
}


def test_session_identity_key_matches_target_for_codex_non_codex_and_tracking_key():
    codex = Target("thread", "t-1", "Codex chat", instance="/home/u/.codex")
    assert codex.identity == SessionIdentity(provider="codex", kind="thread", id="t-1", instance="/home/u/.codex")
    assert codex.identity.key == '["thread","/home/u/.codex","t-1"]'
    assert codex.identity.key == codex.key

    claude = Target("session", "s-1", "Claude chat", provider="claude", instance="/home/u/.claude")
    assert claude.identity.key == '["claude","session","/home/u/.claude","s-1"]'
    assert claude.identity.key == claude.key

    tracked = Target("session", "s-2", "Hydrated chat", provider="antigravity", instance="/home/u/.agy", tracking_key="custom-track")
    assert tracked.identity.key == "custom-track"
    assert tracked.identity.key == tracked.key

    assert SessionIdentity.from_dict(tracked.identity.to_dict()) == tracked.identity


def test_session_snapshot_excludes_preferences_and_parses_statuses():
    snapshot_fields = {f.name for f in fields(SessionSnapshot)}
    assert snapshot_fields.isdisjoint(_PREFERENCE_FIELDS)

    snap = SessionSnapshot(
        identity=SessionIdentity(provider="codex", kind="thread", id="t-1", instance="/codex"),
        title="Demo",
        task_status="Waiting for approval",
        goal_status="Usage limited",
    )
    assert snap.parsed_task_status is TaskStatus.WAITING_FOR_APPROVAL
    assert snap.parsed_goal_status is TaskStatus.STOPPED_BY_QUOTA


def test_recovery_policy_round_trip_defaults_and_signal_actions():
    default = RecoveryPolicy()
    assert default.is_default() is True

    policy = RecoveryPolicy(
        send_prompt=False,
        send_goal=True,
        custom_prompt="Resume work",
        custom_prompt_once="tok-1",
        prompt_limit=3,
        goal_limit=-1,
    )
    assert policy.is_default() is False
    assert RecoveryPolicy.from_dict(policy.to_dict()) == policy

    codex_id = SessionIdentity(provider="codex", kind="thread", id="t-1")
    codex_win = SessionIdentity(provider="codex", kind="window", id="w-1")
    claude_id = SessionIdentity(provider="claude", kind="session", id="s-1")
    assert policy.signal_actions(codex_id) == (False, True)
    assert policy.signal_actions(codex_win) == (False, False)
    assert policy.signal_actions(claude_id) == (False, False)
    assert default.signal_actions(codex_id, legacy_goal=True) == (True, True)
    assert default.signal_actions(claude_id, legacy_goal=True) == (True, False)


def test_target_from_parts_and_serialized_format_round_trip():
    original = Target(
        kind="thread",
        id="t-1",
        title="My chat",
        instance="/home/u/.codex",
        pid=1234,
        endpoint="/home/u/.codex/ipc/ipc.sock",
        deeplink="codex://threads/t-1",
        cwd="/repo",
        status="Open in desktop",
        owner_id="owner-1",
        desktop_available=True,
        routing_error="",
        task_status="Running",
        goal_status="Stopped by quota",
        send_prompt=True,
        send_goal=True,
        project_name="proj",
        workspace_name="ws",
        last_active_at=12345.5,
        custom_prompt="Keep going",
        custom_prompt_once="once-1",
        prompt_limit=2,
        goal_limit=5,
        provider="codex",
        new_chat={"provider": "codex", "cwd": "/repo"},
        tracking_key="track-1",
    )
    rebuilt = Target.from_parts(original.snapshot, original.policy)
    assert rebuilt == original
    assert Target.from_dict(original.to_dict()) == original
    assert Target.from_parts(original.snapshot) == replace(
        original,
        send_prompt=None,
        send_goal=None,
        custom_prompt=None,
        custom_prompt_once="",
        prompt_limit=None,
        goal_limit=None,
    )


def test_with_snapshot_preserves_policy_and_rejects_identity_mismatch():
    saved = Target(
        kind="thread",
        id="t-1",
        title="Old title",
        instance="/home/u/.codex",
        task_status="Unavailable",
        goal_status="Unavailable",
        send_prompt=False,
        send_goal=True,
        custom_prompt="Custom text",
        custom_prompt_once="tok-1",
        prompt_limit=4,
        goal_limit=-1,
    )
    refreshed = SessionSnapshot(
        identity=saved.identity,
        title="New title",
        task_status="Idle",
        goal_status="Paused",
        status="Open in desktop",
        owner_id="owner-2",
        desktop_available=True,
    )
    merged = saved.with_snapshot(refreshed)
    assert merged.title == "New title"
    assert merged.task_status == "Idle"
    assert merged.goal_status == "Paused"
    assert merged.owner_id == "owner-2"
    assert merged.policy == saved.policy

    mismatched = SessionSnapshot(
        identity=SessionIdentity(provider="codex", kind="thread", id="t-OTHER", instance="/home/u/.codex"),
        title="Other",
    )
    with pytest.raises(ValueError, match="identity mismatch"):
        saved.with_snapshot(mismatched)

    rekeyed = saved.with_snapshot(mismatched, allow_rekey=True)
    assert rekeyed.id == "t-OTHER"
    assert rekeyed.policy == saved.policy

    assert saved.with_preferences(None) is saved
    other_policy = RecoveryPolicy(send_prompt=True, send_goal=False, custom_prompt="Updated", prompt_limit=1)
    assert saved.with_policy(other_policy).policy == other_policy
    assert saved.with_preferences(other_policy).policy == other_policy
