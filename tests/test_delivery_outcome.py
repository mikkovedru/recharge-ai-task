"""Unit tests for canonical DeliveryOutcome and action-level DeliveryResult outcomes."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from recharge_ai_task.config import AppConfig
from recharge_ai_task.delivery_policy import EmptyMessageDraft, UsageLedger
from recharge_ai_task.delivery_status import format_delivery_outcome
from recharge_ai_task.domain import (
    FINAL_DELIVERY_OUTCOMES,
    RETRYABLE_DELIVERY_OUTCOMES,
    ActionOutcome,
    DeliveryOutcome,
    derive_delivery_outcome,
    outcome_to_flags,
)
from recharge_ai_task.codex_ipc import DeliveryUncertain
from recharge_ai_task import target_delivery
from recharge_ai_task.target_delivery import DeliveryResult, send_signals
from recharge_ai_task.targets import Target


def _codex_target(tmp_path, *, send_prompt=True, send_goal=True):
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
        goal_status="Stopped by quota",
        send_prompt=send_prompt,
        send_goal=send_goal,
    )


def test_delivery_outcome_enum_and_partition():
    expected = {
        DeliveryOutcome.ACCEPTED,
        DeliveryOutcome.ALREADY_SATISFIED,
        DeliveryOutcome.TEMPORARILY_WITHHELD,
        DeliveryOutcome.PERMANENTLY_REJECTED,
        DeliveryOutcome.UNCERTAIN,
        DeliveryOutcome.CANCELLED,
    }
    assert set(DeliveryOutcome) == expected
    for member in DeliveryOutcome:
        assert isinstance(member, str)
        assert str(member) == member.value
        flags = outcome_to_flags(member)
        assert set(flags) == {"success", "retryable", "skipped", "uncertain"}
    assert FINAL_DELIVERY_OUTCOMES | RETRYABLE_DELIVERY_OUTCOMES == expected
    assert FINAL_DELIVERY_OUTCOMES.isdisjoint(RETRYABLE_DELIVERY_OUTCOMES)


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (dict(success=True, retryable=True, skipped=False, uncertain=False), DeliveryOutcome.ACCEPTED),
        (dict(success=True, retryable=True, skipped=True, uncertain=False), DeliveryOutcome.ALREADY_SATISFIED),
        (dict(success=False, retryable=True, skipped=False, uncertain=False), DeliveryOutcome.TEMPORARILY_WITHHELD),
        (dict(success=False, retryable=False, skipped=False, uncertain=False), DeliveryOutcome.PERMANENTLY_REJECTED),
        (dict(success=False, retryable=False, skipped=False, uncertain=True), DeliveryOutcome.UNCERTAIN),
        (dict(success=False, retryable=True, skipped=False, uncertain=True), DeliveryOutcome.UNCERTAIN),
        (dict(success=False, retryable=True, skipped=False, uncertain=False, cancelled=True), DeliveryOutcome.CANCELLED),
        (dict(success=True, retryable=True, skipped=True, uncertain=True, cancelled=True), DeliveryOutcome.CANCELLED),
    ],
)
def test_derive_delivery_outcome_precedence(flags, expected):
    assert derive_delivery_outcome(**flags) is expected


def test_delivery_result_legacy_and_explicit_outcome_consistency(tmp_path):
    target = _codex_target(tmp_path)

    accepted = DeliveryResult(target, True, "Signal accepted")
    assert accepted.outcome is DeliveryOutcome.ACCEPTED

    skipped = DeliveryResult(target, True, "Skipped — goal is complete", skipped=True, terminal_state="complete")
    assert skipped.outcome is DeliveryOutcome.ALREADY_SATISFIED

    withheld = DeliveryResult(target, False, "Temporary error")
    assert withheld.outcome is DeliveryOutcome.TEMPORARILY_WITHHELD

    rejected = DeliveryResult(target, False, "Profile mismatch", retryable=False)
    assert rejected.outcome is DeliveryOutcome.PERMANENTLY_REJECTED

    uncertain = DeliveryResult(target, False, "Unconfirmed", retryable=False, uncertain=True)
    assert uncertain.outcome is DeliveryOutcome.UNCERTAIN

    explicit_cancelled = DeliveryResult(target, detail="Stopped", outcome=DeliveryOutcome.CANCELLED)
    assert explicit_cancelled.outcome is DeliveryOutcome.CANCELLED
    assert (explicit_cancelled.success, explicit_cancelled.retryable, explicit_cancelled.skipped, explicit_cancelled.uncertain) == (False, True, False, False)

    # Explicit outcome synchronizes contradictory legacy booleans.
    synced = DeliveryResult(target, True, "Forced uncertain", outcome=DeliveryOutcome.UNCERTAIN)
    assert synced.outcome is DeliveryOutcome.UNCERTAIN
    assert (synced.success, synced.retryable, synced.skipped, synced.uncertain) == (False, False, False, True)

    updated = replace(explicit_cancelled, detail="Stopped by user")
    assert updated.outcome is DeliveryOutcome.CANCELLED
    assert updated.retryable is True

    coerced = ActionOutcome("prompt", "accepted", "ok")
    assert coerced.outcome is DeliveryOutcome.ACCEPTED

    with pytest.raises(ValueError):
        DeliveryResult(target, detail="Bad", outcome="not-an-outcome")


@pytest.mark.parametrize(
    ("goal_res", "prompt_res", "expected_overall", "expected_goal", "expected_prompt"),
    [
        (
            dict(success=True, detail="already active", skipped=True),
            dict(success=True, detail="sent"),
            DeliveryOutcome.ACCEPTED,
            DeliveryOutcome.ALREADY_SATISFIED,
            DeliveryOutcome.ACCEPTED,
        ),
        (
            dict(success=True, detail="resumed"),
            dict(success=False, detail="transient", retryable=True),
            DeliveryOutcome.TEMPORARILY_WITHHELD,
            DeliveryOutcome.ACCEPTED,
            DeliveryOutcome.TEMPORARILY_WITHHELD,
        ),
        (
            dict(success=True, detail="resumed"),
            dict(success=False, detail="bad route", retryable=False),
            DeliveryOutcome.PERMANENTLY_REJECTED,
            DeliveryOutcome.ACCEPTED,
            DeliveryOutcome.PERMANENTLY_REJECTED,
        ),
        (
            dict(success=True, detail="resumed"),
            dict(success=False, detail="lost ack", retryable=False, uncertain=True),
            DeliveryOutcome.UNCERTAIN,
            DeliveryOutcome.ACCEPTED,
            DeliveryOutcome.UNCERTAIN,
        ),
        (
            dict(success=False, detail="goal unconfirmed", retryable=False, uncertain=True),
            dict(success=True, detail="sent"),
            DeliveryOutcome.UNCERTAIN,
            DeliveryOutcome.UNCERTAIN,
            DeliveryOutcome.ACCEPTED,
        ),
        (
            dict(success=True, detail="goal complete", skipped=True),
            dict(success=True, detail="skipped", skipped=True),
            DeliveryOutcome.ALREADY_SATISFIED,
            DeliveryOutcome.ALREADY_SATISFIED,
            DeliveryOutcome.ALREADY_SATISFIED,
        ),
    ],
)
def test_send_signals_populates_dual_action_outcomes(
    monkeypatch,
    tmp_path,
    goal_res,
    prompt_res,
    expected_overall,
    expected_goal,
    expected_prompt,
):
    target = _codex_target(tmp_path, send_prompt=True, send_goal=True)
    monkeypatch.setattr(AppConfig, "load", staticmethod(lambda: AppConfig()))
    monkeypatch.setattr("recharge_ai_task.activity.record", lambda *a, **kw: None)
    monkeypatch.setattr(
        target_delivery,
        "recover_target",
        lambda t, *a, **kw: DeliveryResult(t, **goal_res),
    )
    monkeypatch.setattr(
        target_delivery,
        "deliver_targets",
        lambda targets, *a, **kw: [DeliveryResult(targets[0], **prompt_res)],
    )

    result, = send_signals([target], "Continue")
    assert result.outcome is expected_overall
    assert [(a.action, a.outcome) for a in result.action_outcomes] == [
        ("goal", expected_goal),
        ("prompt", expected_prompt),
    ]


def test_send_signals_single_action_and_withheld_outcomes(monkeypatch, tmp_path):
    monkeypatch.setattr(AppConfig, "load", staticmethod(lambda: AppConfig(prompt_limit=1, goal_limit=1)))
    monkeypatch.setattr("recharge_ai_task.activity.record", lambda *a, **kw: None)

    empty_target = _codex_target(tmp_path, send_prompt=True, send_goal=False)
    empty_res, = send_signals([empty_target], "   ")
    assert empty_res.outcome is DeliveryOutcome.TEMPORARILY_WITHHELD
    assert [(a.action, a.outcome) for a in empty_res.action_outcomes] == [
        ("prompt", DeliveryOutcome.TEMPORARILY_WITHHELD),
    ]

    # Exhaust prompt allowance while goal remains eligible.
    dual_target = _codex_target(tmp_path, send_prompt=True, send_goal=True)
    ledger = UsageLedger()
    attempt, _ = ledger.reserve_prompt(dual_target, 1, "hi", "hi")
    ledger.finish(attempt, "sent")
    monkeypatch.setattr(
        target_delivery,
        "recover_target",
        lambda t, *a, **kw: DeliveryResult(
            t, detail="resumed", outcome=DeliveryOutcome.ACCEPTED,
            action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ACCEPTED, "resumed"),),
        ),
    )
    withheld_res, = send_signals([dual_target], "Continue")
    assert withheld_res.outcome is DeliveryOutcome.ACCEPTED
    assert [(a.action, a.outcome) for a in withheld_res.action_outcomes] == [
        ("goal", DeliveryOutcome.ACCEPTED),
        ("prompt", DeliveryOutcome.ALREADY_SATISFIED),
    ]
    assert "message limit reached" in withheld_res.detail


def test_send_signals_prompt_exception_maps_outcome(monkeypatch, tmp_path):
    target = _codex_target(tmp_path, send_prompt=True, send_goal=True)
    monkeypatch.setattr(AppConfig, "load", staticmethod(lambda: AppConfig()))
    monkeypatch.setattr("recharge_ai_task.activity.record", lambda *a, **kw: None)
    monkeypatch.setattr(
        target_delivery,
        "recover_target",
        lambda t, *a, **kw: DeliveryResult(t, detail="resumed", outcome=DeliveryOutcome.ACCEPTED),
    )

    def raise_empty(*_a, **_kw):
        raise EmptyMessageDraft("empty")

    monkeypatch.setattr(target_delivery, "deliver_targets", raise_empty)
    res_empty, = send_signals([target], "Continue")
    assert res_empty.outcome is DeliveryOutcome.TEMPORARILY_WITHHELD
    assert [(a.action, a.outcome) for a in res_empty.action_outcomes] == [
        ("goal", DeliveryOutcome.ACCEPTED),
        ("prompt", DeliveryOutcome.TEMPORARILY_WITHHELD),
    ]

    def raise_uncertain(*_a, **_kw):
        raise DeliveryUncertain("lost reply")

    monkeypatch.setattr(target_delivery, "deliver_targets", raise_uncertain)
    res_uncertain, = send_signals([target], "Continue")
    assert res_uncertain.outcome is DeliveryOutcome.UNCERTAIN
    assert [(a.action, a.outcome) for a in res_uncertain.action_outcomes] == [
        ("goal", DeliveryOutcome.ACCEPTED),
        ("prompt", DeliveryOutcome.UNCERTAIN),
    ]


def test_format_delivery_outcome_handles_actions_and_legacy_objects(tmp_path):
    target = _codex_target(tmp_path)
    single = DeliveryResult(target, detail="ok", outcome=DeliveryOutcome.ACCEPTED)
    assert format_delivery_outcome(single) == "accepted"

    dual = DeliveryResult(
        target,
        detail="combined",
        outcome=DeliveryOutcome.UNCERTAIN,
        action_outcomes=(
            ActionOutcome("goal", DeliveryOutcome.ACCEPTED, "ok"),
            ActionOutcome("prompt", DeliveryOutcome.UNCERTAIN, "lost"),
        ),
    )
    assert format_delivery_outcome(dual) == "uncertain (goal: accepted, prompt: uncertain)"

    legacy = SimpleNamespace(success=False, retryable=False, skipped=False, uncertain=False)
    assert format_delivery_outcome(legacy) == "permanently_rejected"


def test_watch_uses_delivery_outcome_for_retry_and_followup_push(monkeypatch, tmp_path):
    from recharge_ai_task import watch
    from recharge_ai_task.quota import Quota, RateWindow

    target = _codex_target(tmp_path, send_prompt=True, send_goal=False)
    target = replace(target, goal_status="No goal")
    monkeypatch.setattr(watch, "discover_codex", lambda *_: "codex")
    monkeypatch.setattr(
        watch,
        "fetch_quota",
        lambda *a, **kw: Quota("plus", RateWindow(0, 300, 10000), RateWindow(0, 10080, 10000), False),
    )
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda *a, **kw: True)
    monkeypatch.setattr("recharge_ai_task.delivery_status.append_status", lambda d, _t: d)
    pushed = []
    monkeypatch.setattr(
        "recharge_ai_task.followup_queue.push_ready_native_followups",
        lambda t, **kw: pushed.append(t.id) or [],
    )
    def run_once(outcome):
        pushed.clear()
        stop = watch.StopEvent()
        state = watch.WatchState(pending=True, wake_at=0, recovered_at=0, startup_checked=True)
        monkeypatch.setattr(
            watch,
            "send_signals",
            lambda targets, *a, **kw: [DeliveryResult(targets[0], detail="d", outcome=outcome)],
        )
        # Stop after the first wait following delivery.
        monkeypatch.setattr(stop, "wait", lambda *_a, **_kw: stop.set())
        watch.run_desktop_watch(
            watch.WatchConfig(desktop_targets=(target,), state=state, poll_seconds=1, grace_seconds=0),
            stop,
        )
        return state, list(pushed)

    for retry_outcome in (DeliveryOutcome.TEMPORARILY_WITHHELD, DeliveryOutcome.CANCELLED):
        state, sent_followups = run_once(retry_outcome)
        assert target.key not in state.delivered
        assert state.pending is True
        assert sent_followups == []

    for final_outcome in (
        DeliveryOutcome.ALREADY_SATISFIED,
        DeliveryOutcome.PERMANENTLY_REJECTED,
        DeliveryOutcome.UNCERTAIN,
    ):
        state, sent_followups = run_once(final_outcome)
        assert target.key in state.delivered
        assert state.pending is False
        assert sent_followups == []

    state, sent_followups = run_once(DeliveryOutcome.ACCEPTED)
    assert target.key in state.delivered
    assert state.pending is False
    assert sent_followups == [target.id]
