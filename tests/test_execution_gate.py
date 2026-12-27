"""Tests for centralized fail-closed execution policy gate (Review item 6.1)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from recharge_ai_task import followup_queue, google_ai, opencode, session_catalog, target_delivery, watch
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.scheduler import (
    BlockReason,
    ExecutionContext,
    GateDecision,
    evaluate_execution_gate,
)
from recharge_ai_task.targets import Target


def _codex_target(tmp_path: Path, **overrides) -> Target:
    profile = tmp_path / "codex-home"
    profile.mkdir(exist_ok=True)
    proj = tmp_path / "project"
    proj.mkdir(exist_ok=True)
    base = Target(
        "thread",
        "t-1",
        "Chat",
        provider="codex",
        instance=str(profile),
        cwd=str(proj),
        task_status="Idle",
        goal_status="Active",
        send_prompt=True,
        send_goal=False,
    )
    return replace(base, **overrides) if overrides else base


def test_allowed_execution_returns_clean_decision(tmp_path: Path) -> None:
    target = _codex_target(tmp_path)
    decision = evaluate_execution_gate(
        ExecutionContext(
            target=target,
            action="prompt",
            quota_known=True,
            current_profile=target.instance,
            expected_cwd=target.cwd,
        )
    )
    assert isinstance(decision, GateDecision)
    assert decision.allowed is True
    assert decision.reasons == ()
    assert decision.primary_reason is None


@pytest.mark.parametrize(
    "reason,ctx_kwargs,target_overrides",
    [
        (BlockReason.GLOBAL_PAUSED, {"global_paused": True}, {}),
        (BlockReason.PROVIDER_PAUSED, {"paused_providers": frozenset({"codex"})}, {}),
        (BlockReason.UNKNOWN_QUOTA, {"quota_known": False}, {}),
        (BlockReason.UNVERIFIED_TARGET, {}, {"id": ""}),
        (BlockReason.UNREADABLE_SETTINGS, {"settings_readable": False}, {}),
        (BlockReason.PROFILE_MISMATCH, {"current_profile": "/other/profile"}, {}),
        (BlockReason.UNRESOLVED_UNCERTAIN, {"unresolved_uncertain": True}, {}),
        (BlockReason.PAUSED_GOAL, {"action": "goal"}, {"goal_status": "Paused"}),
        (BlockReason.ACTIVE_PROVIDER_RETRY, {"active_retry_backoff": True, "retry_detail": "backoff 5s"}, {}),
        (BlockReason.CHANGED_PROJECT_PATH, {"expected_cwd": "/moved/project"}, {}),
        (BlockReason.APPROVAL_REQUIRED, {}, {"task_status": "Waiting for approval"}),
        (BlockReason.SESSION_BUSY, {}, {"task_status": "Running"}),
    ],
)
def test_every_block_reason_fails_closed(
    tmp_path: Path,
    reason: BlockReason,
    ctx_kwargs: dict,
    target_overrides: dict,
) -> None:
    target = _codex_target(tmp_path, **target_overrides)
    decision = evaluate_execution_gate(ExecutionContext(target=target, **ctx_kwargs))
    assert decision.allowed is False
    assert reason in decision.reasons
    assert decision.primary_reason is reason
    assert decision.detail


def test_unverified_target_with_require_live_status_and_routing_error(tmp_path: Path) -> None:
    target = _codex_target(tmp_path, task_status="Unavailable")
    # Default permits delivery-layer live verification.
    assert evaluate_execution_gate(ExecutionContext(target=target)).allowed is True
    # Explicit require_live_status fails closed.
    dec = evaluate_execution_gate(ExecutionContext(target=target, require_live_status=True))
    assert dec.allowed is False and dec.primary_reason is BlockReason.UNVERIFIED_TARGET

    routed = _codex_target(tmp_path, routing_error="Profile endpoint unreachable")
    dec_route = evaluate_execution_gate(ExecutionContext(target=routed))
    assert dec_route.allowed is False and dec_route.primary_reason is BlockReason.UNVERIFIED_TARGET


def test_unknown_quota_applies_only_to_shared_quota_providers(tmp_path: Path) -> None:
    gemini = _codex_target(tmp_path, kind="session", provider="gemini")
    assert evaluate_execution_gate(ExecutionContext(target=gemini, quota_known=False)).allowed is True


def test_multi_reason_aggregation_and_manual_override_boundaries(tmp_path: Path) -> None:
    target = _codex_target(tmp_path, task_status="Running", goal_status="Paused")
    ctx = ExecutionContext(
        target=target,
        action="goal",
        global_paused=True,
        paused_providers=frozenset({"codex"}),
        quota_known=False,
        settings_readable=False,
        current_profile="/different-profile",
        expected_cwd="/other-cwd",
        unresolved_uncertain=True,
        active_retry_backoff=True,
    )
    auto = evaluate_execution_gate(ctx)
    assert auto.allowed is False
    assert set(auto.reasons) == {
        BlockReason.GLOBAL_PAUSED,
        BlockReason.PROVIDER_PAUSED,
        BlockReason.UNREADABLE_SETTINGS,
        BlockReason.UNKNOWN_QUOTA,
        BlockReason.PROFILE_MISMATCH,
        BlockReason.UNRESOLVED_UNCERTAIN,
        BlockReason.PAUSED_GOAL,
        BlockReason.ACTIVE_PROVIDER_RETRY,
        BlockReason.CHANGED_PROJECT_PATH,
        BlockReason.SESSION_BUSY,
    }

    # Manual overrides pause/quota/goal/backoff/approval/busy, never safety invariants.
    manual = evaluate_execution_gate(replace(ctx, manual=True))
    assert manual.allowed is False
    assert set(manual.reasons) == {
        BlockReason.UNREADABLE_SETTINGS,
        BlockReason.PROFILE_MISMATCH,
        BlockReason.UNRESOLVED_UNCERTAIN,
        BlockReason.CHANGED_PROJECT_PATH,
    }


def test_noquota_watch_blocks_changed_project_path_via_gate(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg_dir))
    old_cwd = tmp_path / "repo-old"
    new_cwd = tmp_path / "repo-new"
    old_cwd.mkdir()
    new_cwd.mkdir()

    saved = Target(
        "session", "s1", "Moved Chat", provider="gemini", instance=str(tmp_path),
        cwd=str(old_cwd), task_status="Error", last_active_at=100.0, send_prompt=True,
    )
    fresh = replace(saved, cwd=str(new_cwd), send_prompt=None, send_goal=None)
    monkeypatch.setattr(session_catalog, "validate_session", lambda *_: fresh)
    monkeypatch.setattr(session_catalog, "quota_profile_matches", lambda *_: True)
    monkeypatch.setattr(google_ai, "gemini_session_limit_state", lambda *_: "quota")
    monkeypatch.setattr(opencode, "session_limit_state", lambda *_: "quota")
    monkeypatch.setattr(followup_queue, "process_followups", lambda *_, **__: [])
    monkeypatch.setattr(watch, "send_signals", lambda *_, **__: pytest.fail("Moved project must not send"))

    class OneTick:
        done = False
        def is_set(self): return self.done
        def wait(self, _): self.done = True

    cfg = watch.WatchConfig(provider="gemini", desktop_targets=(saved,), grace_seconds=0)
    assert watch.run_desktop_watch(cfg, OneTick()) == 0


def test_followup_dispatch_skips_when_gate_blocks_approval_or_routing_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    target = _codex_target(tmp_path, task_status="Waiting for approval")
    item = followup_queue.add_followup(target, kind="message", text="Next")
    outcome = followup_queue._dispatch_codex_watched(target, item)
    assert outcome.status == "skipped"
    assert "waiting" in outcome.detail.lower()
    assert followup_queue.list_followups(target.key)[0].status == "queued"

    routed = _codex_target(tmp_path, task_status="Idle", routing_error="Bad endpoint")
    outcome2 = followup_queue._dispatch_codex_watched(routed, item)
    assert outcome2.status == "skipped"
    assert "bad endpoint" in outcome2.detail.lower()


def test_codex_status_deferral_does_not_apply_to_other_providers_or_windows():
    from recharge_ai_task.targets import Target
    busy_session = Target('session', 'one', 'Chat', provider='antigravity', task_status='Running')
    busy_window = Target('window', 'one', 'Window', provider='codex', task_status='Running')
    for target in (busy_session, busy_window):
        decision = evaluate_execution_gate(ExecutionContext(target=target, defer_codex_thread_status=True))
        assert BlockReason.SESSION_BUSY in decision.reasons
    thread = Target('thread', 'one', 'Chat', provider='codex', task_status='Running', goal_status='Paused')
    decision = evaluate_execution_gate(ExecutionContext(target=thread, action='goal', defer_codex_thread_status=True,
                                                         global_paused=True))
    assert BlockReason.GLOBAL_PAUSED in decision.reasons
    assert BlockReason.SESSION_BUSY not in decision.reasons
    assert BlockReason.PAUSED_GOAL not in decision.reasons
