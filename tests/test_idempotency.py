"""Tests for durable pre-dispatch idempotency keys (Review item 5.2)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import time

import pytest

from recharge_ai_task import followup_queue, queued_chats, target_delivery as delivery
from recharge_ai_task.config import AppConfig
from recharge_ai_task.delivery_policy import ActionBudget, UsageLedger
from recharge_ai_task.domain.errors import DeliveryUncertain, SessionBusy
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.new_chat import NewChatRequest
from recharge_ai_task.storage import (
    IdempotencyAlreadySatisfied,
    IdempotencyStore,
    OperationKey,
    SCHEMA_VERSION,
    make_operation_key,
    open_recharge_db,
)
from recharge_ai_task.targets import Target

SAMPLE_TARGET = Target("thread", "sess-1", "Idempotent Chat", provider="codex", instance="/tmp/codex")


def _cfg(tmp_path: Path, monkeypatch) -> Path:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    return cfg


def test_operation_key_format_normalization_and_validation() -> None:
    k1 = make_operation_key(" Codex ", "/prof", "codex:t:1", "reset-100", "PROMPT", "uuid-1")
    assert isinstance(k1, OperationKey)
    assert k1.scope_key == "codex|/prof|codex:t:1|reset-100|prompt"
    assert k1.idempotency_key == "codex|/prof|codex:t:1|reset-100|prompt/uuid-1"

    # Auto-generated UUIDs produce distinct idempotency keys under the same scope.
    k2 = make_operation_key("codex", "/prof", "codex:t:1", "reset-100", "prompt")
    k3 = make_operation_key("codex", "/prof", "codex:t:1", "reset-100", "prompt")
    assert k2.scope_key == k3.scope_key == k1.scope_key
    assert k2.idempotency_key != k3.idempotency_key

    with pytest.raises(ValueError):
        make_operation_key("codex", "/prof", "", "c", "prompt")
    with pytest.raises(ValueError):
        make_operation_key("codex", "/prof", "s", "c", "")


def test_schema_v2_creates_idempotency_table_and_nullable_columns(tmp_path: Path, monkeypatch) -> None:
    _cfg(tmp_path, monkeypatch)
    with closing(open_recharge_db()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        assert "0003_idempotency_keys" in migrations
        for table in ("attempts", "followups", "tasks"):
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            assert "idempotency_key" in cols


def test_reserve_prevents_concurrent_and_duplicate_dispatch_in_same_cycle(tmp_path: Path, monkeypatch) -> None:
    _cfg(tmp_path, monkeypatch)
    store = IdempotencyStore()

    def attempt(idx: int) -> str | None:
        key = make_operation_key("codex", "/p", "s1", "cycle-1", "prompt", f"op-{idx}")
        try:
            return store.reserve(key).idempotency_key
        except SessionBusy:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    winner = winners[0]

    # Dispatched blocks new reservations in the same cycle.
    store.mark_dispatched(winner, native_request_id="req-123")
    with pytest.raises(SessionBusy):
        store.reserve(make_operation_key("codex", "/p", "s1", "cycle-1", "prompt", "op-after"))

    # Accepted raises IdempotencyAlreadySatisfied in the same cycle.
    store.mark_outcome(winner, DeliveryOutcome.ACCEPTED, detail="ok")
    with pytest.raises(IdempotencyAlreadySatisfied) as exc_info:
        store.reserve(make_operation_key("codex", "/p", "s1", "cycle-1", "prompt", "op-dup"))
    assert exc_info.value.record is not None
    assert exc_info.value.record.native_request_id == "req-123"

    # A new recovery cycle is allowed once the prior cycle is accepted.
    next_key = make_operation_key("codex", "/p", "s1", "cycle-2", "prompt", "op-next")
    assert store.reserve(next_key).state == "reserved"


def test_reclaims_dead_reserved_only_never_dispatched_or_uncertain(tmp_path: Path, monkeypatch) -> None:
    _cfg(tmp_path, monkeypatch)
    store = IdempotencyStore()

    # Dead-process reserved claim is safely reclaimed.
    dead_key = make_operation_key("codex", "/p", "s-reclaim", "c1", "prompt", "dead-op")
    store.reserve(dead_key)
    with closing(open_recharge_db()) as db, db:
        db.execute(
            "UPDATE idempotency_keys SET owner_pid=999999, owner_created_at=1.0 WHERE idempotency_key=?",
            (dead_key.idempotency_key,),
        )
    replacement = make_operation_key("codex", "/p", "s-reclaim", "c1", "prompt", "live-op")
    rec = store.reserve(replacement)
    assert rec.state == "reserved"
    assert store.get(dead_key.idempotency_key).state == "cancelled"

    # Dead-process dispatched claim is NEVER auto-reclaimed.
    disp_key = make_operation_key("codex", "/p", "s-disp", "c1", "prompt", "disp-op")
    store.reserve(disp_key)
    store.mark_dispatched(disp_key.idempotency_key)
    with closing(open_recharge_db()) as db, db:
        db.execute(
            "UPDATE idempotency_keys SET owner_pid=999999, owner_created_at=1.0 WHERE idempotency_key=?",
            (disp_key.idempotency_key,),
        )
    with pytest.raises(SessionBusy):
        store.reserve(make_operation_key("codex", "/p", "s-disp", "c1", "prompt", "disp-op-2"))
    assert store.get(disp_key.idempotency_key).state == "dispatched"


def test_uncertain_blocks_until_explicitly_resolved(tmp_path: Path, monkeypatch) -> None:
    _cfg(tmp_path, monkeypatch)
    store = IdempotencyStore()
    key = make_operation_key("codex", "/p", "s-unc", "c1", "prompt", "op-1")
    store.reserve(key)
    store.mark_dispatched(key.idempotency_key)
    store.mark_outcome(key.idempotency_key, DeliveryOutcome.UNCERTAIN, detail="lost ack")

    assert store.has_unresolved_uncertain("s-unc", action="prompt") is True
    assert store.has_unresolved_uncertain("s-unc", action="goal") is False

    # Blocks even a different recovery cycle for the same (session, action).
    with pytest.raises(DeliveryUncertain):
        store.reserve(make_operation_key("codex", "/p", "s-unc", "c2", "prompt", "op-2"))

    # Independent action on the same session is not blocked.
    goal_key = make_operation_key("codex", "/p", "s-unc", "c2", "goal", "op-goal")
    assert store.reserve(goal_key).state == "reserved"

    with pytest.raises(ValueError, match="Invalid uncertain resolution"):
        store.resolve_uncertain(key.idempotency_key, resolution="pending")

    resolved = store.resolve_uncertain(key.idempotency_key, resolution="rejected", detail="confirmed not sent")
    assert resolved.state == "rejected"
    assert store.has_unresolved_uncertain("s-unc", action="prompt") is False

    # Retry with the exact same operation_uuid reuses the key after rejection.
    reused = store.reserve(key)
    assert reused.idempotency_key == key.idempotency_key
    assert reused.state == "reserved"

    with pytest.raises(ValueError, match="non-uncertain"):
        store.resolve_uncertain(key.idempotency_key, resolution="cancelled")

    listed = store.list_records(session_key="s-unc", state="reserved")
    assert {r.idempotency_key for r in listed} == {key.idempotency_key, goal_key.idempotency_key}


def test_action_budget_and_send_signals_persist_idempotency_keys(tmp_path: Path, monkeypatch) -> None:
    _cfg(tmp_path, monkeypatch)
    ledger = UsageLedger()
    store = IdempotencyStore()
    budget = ActionBudget(ledger, SAMPLE_TARGET, AppConfig(), message="Continue", recovery_cycle="rc-1")

    budget.perform("prompt", lambda: "ok")
    idem_key = budget.idempotency_keys["prompt"]
    assert store.get(idem_key).state == "accepted"

    with closing(open_recharge_db()) as db:
        row = db.execute("SELECT idempotency_key FROM attempts WHERE id=?", (budget.attempt_ids["prompt"],)).fetchone()
        assert row[0] == idem_key

    # Second send in the same recovery_cycle is rejected as already satisfied.
    monkeypatch.setattr(delivery, "_send_thread", lambda *a, **kw: None)
    dup = delivery.send_signals([SAMPLE_TARGET], "Continue", recovery_cycle="rc-1")[0]
    assert dup.outcome is DeliveryOutcome.ALREADY_SATISFIED

    # Uncertain outcome blocks subsequent sends even in a new recovery_cycle.
    def _uncertain(*_a, **_kw):
        raise DeliveryUncertain("timeout after send")

    monkeypatch.setattr(delivery, "_send_thread", _uncertain)
    res_unc = delivery.send_signals([SAMPLE_TARGET], "Continue", recovery_cycle="rc-2")[0]
    assert res_unc.outcome is DeliveryOutcome.UNCERTAIN
    assert store.has_unresolved_uncertain(SAMPLE_TARGET.key, action="prompt") is True

    res_blocked = delivery.send_signals([SAMPLE_TARGET], "Continue", recovery_cycle="rc-3")[0]
    assert res_blocked.outcome is DeliveryOutcome.UNCERTAIN
    assert res_blocked.detail == "Delivery needs confirmation. Review delivery before sending again."
    assert "Unresolved uncertain" not in res_blocked.detail


def test_followup_queue_and_queued_chats_persist_idempotency_key(tmp_path: Path, monkeypatch) -> None:
    _cfg(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    profile = tmp_path / "codex"
    profile.mkdir()

    # Follow-up queue claim & finish persist idempotency_key and native_request_id.
    item = followup_queue.add_followup(SAMPLE_TARGET, kind="message", text="Next step")
    claimed = followup_queue._claim_item(item.id)
    assert claimed is not None and claimed.idempotency_key
    store = IdempotencyStore()
    assert store.get(claimed.idempotency_key).state == "dispatched"

    finished = followup_queue._finish_item(
        claimed.id,
        status="native_queued",
        native_id="nat-42",
        detail="queued",
        delivery_mode="native",
    )
    assert finished.idempotency_key == claimed.idempotency_key
    rec = store.get(claimed.idempotency_key)
    assert rec.state == "accepted"
    assert rec.native_request_id == "nat-42"

    # Queued new chat persists durable idempotency_key in tasks.
    target = queued_chats.queue_chat(NewChatRequest("codex", str(work), "Start", profile=str(profile))).target
    snap = queued_chats.snapshot(target.key)
    assert snap is not None and snap["idempotency_key"]
    assert target.id in snap["idempotency_key"]
