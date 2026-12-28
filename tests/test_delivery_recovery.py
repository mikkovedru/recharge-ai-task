from dataclasses import replace

import pytest

from recharge_ai_task.delivery_recovery import recovery_status, resolve_delivery, unresolved_deliveries, unresolved_delivery, user_facing_uncertain_detail
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.domain.errors import DeliveryUncertain
from recharge_ai_task.delivery_policy import ActionBudget, UsageLedger
from recharge_ai_task.config import AppConfig
from recharge_ai_task.storage.idempotency import IdempotencyAlreadySatisfied, IdempotencyStore, make_operation_key


class Target:
    key = "[\"antigravity\",\"session\",\"/profile\",\"cid\"]"
    title = "Improving Presentation And Navigation Performance"
    provider = "antigravity"
    instance = "/profile"
    custom_prompt = None
    custom_prompt_once = ""
    prompt_limit = None
    goal_limit = None


def _uncertain(tmp_path):
    store = IdempotencyStore(tmp_path / "recharge.sqlite")
    key = make_operation_key("antigravity", "/profile", Target.key, "cycle-1", "prompt", "old")
    store.reserve(key)
    store.mark_dispatched(key.idempotency_key)
    store.mark_outcome(key.idempotency_key, DeliveryOutcome.UNCERTAIN, detail="No provider acknowledgement")
    return store, key


def test_status_is_user_facing_and_separates_count_reset(tmp_path):
    store, _ = _uncertain(tmp_path)
    delivery = unresolved_delivery(Target(), store=store)
    assert delivery.status_text == "Delivery needs confirmation"
    status, detail = recovery_status(Target(), store=store)
    assert status == "Delivery needs confirmation"
    assert "count resets do not resolve" in detail


def test_multiple_uncertain_operations_select_oldest_and_report_remaining(tmp_path):
    store, old = _uncertain(tmp_path)
    newer = make_operation_key("antigravity", "/profile", Target.key, "cycle-2", "prompt", "newer")
    store.reserve(newer, check_session_uncertain=False); store.mark_dispatched(newer.idempotency_key)
    store.mark_outcome(newer.idempotency_key, DeliveryOutcome.UNCERTAIN, detail="Second uncertainty")
    delivery = unresolved_delivery(Target(), store=store)
    assert delivery.record.idempotency_key == old.idempotency_key
    assert delivery.remaining_count == 2
    assert "1 more remain" in recovery_status(Target(), store=store)[1]
    resolve_delivery(delivery, "rejected", evidence="Verified not sent", store=store)
    remaining = store.list_records(session_key=Target.key, state="uncertain")
    assert len(remaining) == 1 and remaining[0].idempotency_key == newer.idempotency_key


def test_batch_lookup_reads_many_targets_as_one_projection(tmp_path):
    store, _ = _uncertain(tmp_path)
    class Other(Target):
        key = '["antigravity","session","/profile","other"]'
        title = "Other"
    assert [d.title for d in unresolved_deliveries([Target(), Other()], store=store)] == [Target.title]


@pytest.mark.parametrize("resolution", ["rejected", "cancelled"])
def test_resolution_is_exact_key_and_allows_new_recovery_cycle(tmp_path, resolution):
    store, old = _uncertain(tmp_path)
    delivery = unresolved_delivery(Target(), store=store)
    resolved = resolve_delivery(delivery, resolution, evidence="Verified empty composer and no matching user step", store=store)
    assert resolved.idempotency_key == old.idempotency_key
    assert resolved.state == resolution
    new = make_operation_key("antigravity", "/profile", Target.key, "cycle-2", "prompt", "new")
    assert store.reserve(new).idempotency_key == new.idempotency_key


def test_accepted_resolution_does_not_make_old_operation_replayable(tmp_path):
    store, old = _uncertain(tmp_path)
    delivery = unresolved_delivery(Target(), store=store)
    resolved = resolve_delivery(delivery, "accepted", evidence="Verified already sent", store=store)
    assert resolved.state == "accepted"
    with pytest.raises(IdempotencyAlreadySatisfied):
        store.reserve(make_operation_key("antigravity", "/profile", Target.key, "cycle-1", "prompt", "new"))


def test_resolution_requires_evidence(tmp_path):
    store, _ = _uncertain(tmp_path)
    with pytest.raises(ValueError, match="evidence"):
        resolve_delivery(unresolved_delivery(Target(), store=store), "rejected", evidence="", store=store)


def test_blocked_delivery_uses_concise_user_detail_without_operation_key():
    raw = "Unresolved uncertain prompt operation (private-key); inspect and resolve before dispatching again."
    detail = user_facing_uncertain_detail(raw)
    assert detail == "Delivery needs confirmation. Review delivery before sending again."
    assert "private-key" not in detail


def test_real_action_budget_reset_then_rejected_resolution_preserves_accounting(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    target = Target()
    ledger = UsageLedger()
    first = ActionBudget(ledger, target, AppConfig(), message="Continue", recovery_cycle="old")
    with pytest.raises(DeliveryUncertain):
        first.perform("prompt", lambda: (_ for _ in ()).throw(DeliveryUncertain("ack lost")))
    usage = ledger.usage(target.key, "prompt")
    assert usage.used == 1 and usage.uncertain == 1
    store = first.idempotency_store
    assert store.has_unresolved_uncertain(target.key, action="prompt")
    ledger.reset([target.key])
    assert ledger.usage(target.key, "prompt").used == 0
    record = store.list_records(session_key=target.key, state="uncertain")[0]
    store.resolve_uncertain(record.idempotency_key, resolution="rejected", detail="Verified not sent")
    second = ActionBudget(ledger, target, AppConfig(), message="Continue", recovery_cycle="new")
    second.perform("prompt", lambda: "accepted")
    final = ledger.usage(target.key, "prompt")
    assert final.used == 1 and final.uncertain == 0
