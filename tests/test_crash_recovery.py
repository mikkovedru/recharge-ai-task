"""Crash-recovery fault injection tests across storage, delivery, chat creation, config, and restarts."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import time

import pytest

from recharge_ai_task import (
    config as config_mod,
    delivery_policy,
    followup_store,
    new_chat,
    queued_chats,
    watch,
    watch_state,
)
from recharge_ai_task.config import AppConfig
from recharge_ai_task.delivery_policy import (
    ActionBudget,
    ProcessIdentity,
    UsageLedger,
    current_process_identity,
    effective_message,
)
from recharge_ai_task.domain.errors import DeliveryUncertain, SessionBusy
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.quota import Quota, RateWindow
from recharge_ai_task.storage.database import open_recharge_db, recharge_db_path
from recharge_ai_task.storage.idempotency import IdempotencyStore, make_operation_key
from recharge_ai_task.storage.retry_records import RetryStore, make_failure_id
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target


def _recycled_identity() -> ProcessIdentity:
    live = current_process_identity()
    created = (live.created_at - 3600.0) if live.created_at is not None else 1.0
    return ProcessIdentity(pid=live.pid, created_at=created)


def _available_quota() -> Quota:
    return Quota(
        plan_type="pro",
        primary=RateWindow(used_percent=20.0, window_duration_mins=300, resets_at=int(time.time()) + 3600),
        secondary=None,
        rate_limit_reached=False,
    )


def test_fault_before_db_claim_leaves_clean_state_and_allows_recovery(monkeypatch: pytest.MonkeyPatch):
    target = Target("thread", "before-claim", "Before Claim", provider="codex")
    item = followup_store.add_followup(target, text="queued work")
    ledger = UsageLedger()
    idem = IdempotencyStore(recharge_db_path())
    op_key = make_operation_key("codex", "", target.key, "cycle-1", "prompt", "op-1")

    orig_identity = delivery_policy.current_process_identity

    def boom() -> ProcessIdentity:
        raise RuntimeError("injected crash before DB claim")

    monkeypatch.setattr(delivery_policy, "current_process_identity", boom)
    with pytest.raises(RuntimeError, match="before DB claim"):
        ledger.reserve(target.key, "prompt", limit=1)
    with pytest.raises(RuntimeError, match="before DB claim"):
        idem.reserve(op_key)
    with pytest.raises(RuntimeError, match="before DB claim"):
        followup_store.claim_item(item.id)

    monkeypatch.setattr(delivery_policy, "current_process_identity", orig_identity)
    assert ledger.usage(target.key, "prompt").used == 0
    assert idem.list_records(session_key=target.key) == []
    assert followup_store.get_followup(item.id).status == "queued"
    assert followup_store.get_followup(item.id).owner_pid is None

    # Subsequent recovery succeeds cleanly across all three stores.
    attempt = ledger.reserve(target.key, "prompt", limit=1)
    ledger.finish(attempt, "sent", detail="recovered")
    rec = idem.reserve(op_key)
    assert rec.state == "reserved"
    claimed = followup_store.claim_item(item.id)
    assert claimed is not None and claimed.status == "dispatching"
    followup_store.finish_item(item.id, status="sent", detail="recovered")


def test_after_db_claim_dead_owner_recovered_and_live_owner_protected():
    target = Target("thread", "after-claim", "After Claim", provider="codex")
    dead = _recycled_identity()
    live = current_process_identity()
    db_path = recharge_db_path()

    # IdempotencyStore: dead/recycled reserved owner in same cycle is reclaimed; live owner raises SessionBusy.
    idem = IdempotencyStore(db_path)
    stale_key = make_operation_key("codex", "", target.key, "c1", "prompt", "stale-op")
    idem.reserve(stale_key)
    with closing(open_recharge_db(db_path)) as db, db:
        db.execute(
            "UPDATE idempotency_keys SET owner_pid=?, owner_created_at=? WHERE idempotency_key=?",
            (dead.pid, dead.created_at, stale_key.idempotency_key),
        )
    next_key = make_operation_key("codex", "", target.key, "c1", "prompt", "next-op")
    reserved = idem.reserve(next_key)
    assert reserved.state == "reserved"
    assert idem.get(stale_key.idempotency_key).state == "cancelled"

    live_probe = make_operation_key("codex", "", target.key, "c1", "prompt", "live-probe")
    with pytest.raises(SessionBusy):
        idem.reserve(live_probe)

    # followups: dead/recycled dispatching claim moves to uncertain; live claim stays protected.
    dead_item = followup_store.add_followup(target, text="dead claim")
    followup_store.claim_item(dead_item.id)
    with closing(open_recharge_db(db_path)) as db, db:
        db.execute(
            "UPDATE followups SET owner_pid=?, owner_created_at=? WHERE id=?",
            (dead.pid, dead.created_at, dead_item.id),
        )
    recovered = followup_store.get_followup(dead_item.id)
    assert recovered is not None
    assert recovered.status == "uncertain"
    assert recovered.owner_pid is None

    live_item = followup_store.add_followup(target, text="live claim")
    claimed_live = followup_store.claim_item(live_item.id)
    assert claimed_live is not None
    still_live = followup_store.get_followup(live_item.id)
    assert still_live.status == "dispatching"
    assert still_live.owner_pid == live.pid
    assert followup_store.claim_item(live_item.id) is None

    # UsageLedger: dead/recycled pending custom_once reads as uncertain; live pending blocks reset.
    once_target = replace(target, custom_prompt="ONCE", custom_prompt_once="tok-dead")
    ledger = UsageLedger(db_path)
    attempt, text = ledger.reserve_prompt(once_target, limit=2, message="ONCE", default="DEF")
    assert text == "ONCE"
    with closing(open_recharge_db(db_path)) as db, db:
        db.execute(
            "UPDATE custom_once SET owner_pid=?, owner_created_at=? WHERE target=? AND token=?",
            (dead.pid, dead.created_at, once_target.key, "tok-dead"),
        )
    assert ledger.once_state(once_target.key, "tok-dead") == "uncertain"
    assert effective_message(once_target, "DEF") == "DEF"
    with pytest.raises(ValueError, match="still in progress"):
        ledger.reset([once_target.key])
    ledger.finish(attempt, "failed", detail="cleanup")


def test_uncertain_crash_after_native_request_blocks_duplicate_send():
    target = Target(
        "thread",
        "uncertain-crash",
        "Uncertain Crash",
        provider="codex",
        custom_prompt="ONE_SHOT",
        custom_prompt_once="tok-unc",
    )
    db_path = recharge_db_path()
    ledger = UsageLedger(db_path)
    idem = IdempotencyStore(db_path)
    cfg = AppConfig()

    budget = ActionBudget(
        ledger,
        target,
        cfg,
        source="automatic",
        message="ONE_SHOT",
        default_message="FALLBACK",
        idempotency_store=idem,
        recovery_cycle="cycle-unc-1",
    )

    def send_and_drop() -> str:
        raise DeliveryUncertain("connection dropped after native request sent")

    with pytest.raises(DeliveryUncertain):
        budget.perform("prompt", send_and_drop)

    assert idem.has_unresolved_uncertain(target.key, action="prompt") is True
    assert ledger.once_state(target.key, "tok-unc") == "uncertain"
    assert ledger.usage(target.key, "prompt").uncertain == 1

    # Retrying with explicit recovery cycle stays blocked until explicit resolution.
    retry_budget = ActionBudget(
        ledger,
        target,
        cfg,
        source="automatic",
        message="ONE_SHOT",
        default_message="FALLBACK",
        idempotency_store=idem,
        recovery_cycle="cycle-unc-2",
    )
    with pytest.raises(DeliveryUncertain):
        retry_budget.perform("prompt", lambda: pytest.fail("must not duplicate-send after uncertain crash"))

    # Follow-up uncertain item cannot be re-claimed or silently deleted.
    fu = followup_store.add_followup(target, text="uncertain followup")
    followup_store.claim_item(fu.id)
    followup_store.finish_item(fu.id, status="uncertain", detail="dropped before ack")
    assert followup_store.claim_item(fu.id) is None
    assert followup_store.delete_followup(fu.id, allow_stop_tracking=False) is False
    assert followup_store.stop_tracking_followup(fu.id) is True

    # Explicit resolution unblocks future idempotent dispatch while custom_once stays un-replayed.
    unc_records = [r for r in idem.list_records(session_key=target.key, state="uncertain") if r.action == "prompt"]
    assert len(unc_records) == 1
    idem.resolve_uncertain(unc_records[0].idempotency_key, resolution="cancelled", detail="inspected")
    assert idem.has_unresolved_uncertain(target.key, action="prompt") is False
    assert effective_message(target, "FALLBACK") == "FALLBACK"

    next_key = make_operation_key("codex", "", target.key, "cycle-unc-3", "prompt", "after-resolve")
    assert idem.reserve(next_key).state == "reserved"


def test_queued_new_chat_crash_recovery_prevents_duplicate_creation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cwd = tmp_path / "proj"
    cwd.mkdir()
    profile = tmp_path / "codex-home"
    profile.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(profile))

    # Stage 1: dead owner vs live owner while phase == 'creating'.
    req1 = new_chat.NewChatRequest(provider="codex", cwd=str(cwd), message="Start task 1", profile=str(profile))
    target1 = queued_chats.queue_chat(req1).target
    dead = _recycled_identity()
    with closing(queued_chats._db()) as db, db:
        db.execute(
            "UPDATE tasks SET phase='creating', owner=?, owner_created_at=? WHERE key=?",
            (dead.pid, dead.created_at, target1.key),
        )
    calls = []
    monkeypatch.setattr(new_chat, "start_chat", lambda *a, **kw: calls.append((a, kw)) or pytest.fail("must not recreate"))
    res_dead = queued_chats.execute(target1, "default")
    assert res_dead.uncertain is True
    assert queued_chats.snapshot(target1.key)["phase"] == "uncertain"
    assert calls == []

    req_live = new_chat.NewChatRequest(provider="codex", cwd=str(cwd), message="Start live", profile=str(profile))
    target_live = queued_chats.queue_chat(req_live).target
    live = current_process_identity()
    with closing(queued_chats._db()) as db, db:
        db.execute(
            "UPDATE tasks SET phase='creating', owner=?, owner_created_at=? WHERE key=?",
            (live.pid, live.created_at, target_live.key),
        )
    res_live = queued_chats.execute(target_live, "default")
    assert res_live.uncertain is True
    assert queued_chats.snapshot(target_live.key)["owner"] == live.pid
    assert calls == []

    # Stage 2: crash / DeliveryUncertain inside start_chat after phase='creating' is persisted.
    for label, err in (("crash", RuntimeError("socket reset mid-create")), ("uncertain", DeliveryUncertain("ack lost"))):
        req = new_chat.NewChatRequest(provider="codex", cwd=str(cwd), message=f"Start {label}", profile=str(profile))
        target = queued_chats.queue_chat(req).target
        attempts = []

        def fail_start(*_a, _err=err, _attempts=attempts, **_kw):
            _attempts.append(1)
            raise _err

        monkeypatch.setattr(new_chat, "start_chat", fail_start)
        first = queued_chats.execute(target, "default")
        assert first.uncertain is True
        assert first.outcome is DeliveryOutcome.UNCERTAIN
        assert queued_chats.snapshot(target.key)["phase"] == "uncertain"
        assert len(attempts) == 1

        second = queued_chats.execute(target, "default")
        assert second.uncertain is True
        assert len(attempts) == 1


def test_config_update_crash_preserves_existing_file_and_releases_lock(monkeypatch: pytest.MonkeyPatch):
    AppConfig(continue_prompt="stable", poll_seconds=45).save()
    path = config_mod.config_path()
    original_bytes = path.read_bytes()

    real_replace = os.replace

    def fail_replace(_src, _dst):
        raise OSError("simulated power loss during replace")

    # Failure during os.replace keeps original bytes, leaves no temp files, releases lock.
    monkeypatch.setattr(config_mod.os, "replace", fail_replace)
    with pytest.raises(OSError, match="power loss"):
        AppConfig.update(continue_prompt="broken", poll_seconds=10)
    assert path.read_bytes() == original_bytes
    assert not list(path.parent.glob("config-*.tmp"))

    # Failure inside mutator callback keeps original bytes and releases lock.
    monkeypatch.setattr(config_mod.os, "replace", real_replace)

    def crash_mutator(cfg: AppConfig) -> None:
        cfg.continue_prompt = "half-written"
        raise RuntimeError("crash mid-update")

    with pytest.raises(RuntimeError, match="crash mid-update"):
        AppConfig.update(crash_mutator)
    assert path.read_bytes() == original_bytes

    # Next writer succeeds cleanly.
    updated = AppConfig.update(poll_seconds=60)
    assert updated.poll_seconds == 60
    assert AppConfig.load().continue_prompt == "stable"
    assert AppConfig.load().poll_seconds == 60

    # Concurrent writers with one failing update never corrupt config.json.
    def worker(idx: int) -> bool:
        if idx == 2:
            def bad(_cfg: AppConfig) -> None:
                raise RuntimeError("one worker failed")

            try:
                AppConfig.update(bad)
            except RuntimeError:
                return False
        AppConfig.update(poll_seconds=60 + idx)
        return True

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(worker, range(6)))
    assert outcomes.count(False) == 1
    parsed = json.loads(path.read_text(encoding="utf-8"))
    assert parsed["continue_prompt"] == "stable"
    assert 60 <= parsed["poll_seconds"] <= 65


def test_desktop_watch_restart_preserves_delivered_and_unrelated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(profile_a))

    target_a = Target("thread", "ta", "Target A", provider="codex", instance=str(profile_a), send_prompt=True, send_goal=False)
    target_b = Target("thread", "tb", "Target B", provider="codex", instance=str(profile_a), send_prompt=True, send_goal=False)
    other_state = watch.WatchState(delivered={"other-key"}, pending=True)
    watch_state.save_scope("codex", other_state, profile=str(profile_b))

    initial_state = watch.WatchState(
        pending=True,
        delivered={target_a.key},
        seen_resets={(300, int(time.time()) + 100)},
        recovered_at=time.time() - 10,
        wake_at=time.time() - 1,
        startup_checked=True,
    )
    watch_state.save_scope("codex", initial_state, profile=str(profile_a))

    delivered_calls: list[str] = []
    stop = watch.StopEvent()
    monkeypatch.setattr(stop, "wait", lambda _seconds=None: (stop.set(), True)[1])

    def fake_send(targets_list, _msg, **_kw):
        results = []
        for item in targets_list:
            delivered_calls.append(item.id)
            results.append(DeliveryResult(item, outcome=DeliveryOutcome.ACCEPTED, detail="sent", completed_actions=("prompt",)))
        stop.set()
        return results

    monkeypatch.setattr(watch, "discover_codex", lambda *_a, **_kw: "/fake/codex")
    monkeypatch.setattr(watch, "fetch_quota", lambda *_a, **_kw: _available_quota())
    monkeypatch.setattr(watch, "send_signals", fake_send)

    restarted = watch_state.load_scope("codex", profile=str(profile_a))
    cfg = watch.WatchConfig(
        provider="codex",
        profile=str(profile_a),
        desktop_targets=(target_a, target_b),
        grace_seconds=0,
        poll_seconds=1,
        state=restarted,
        checkpoint=lambda s: watch_state.save_scope("codex", s, profile=str(profile_a)),
    )
    watch.run_desktop_watch(cfg, stop)

    assert delivered_calls == ["tb"]
    persisted_a = watch_state.load_scope("codex", profile=str(profile_a))
    assert target_a.key in persisted_a.delivered and target_b.key in persisted_a.delivered
    persisted_b = watch_state.load_scope("codex", profile=str(profile_b))
    assert persisted_b.delivered == {"other-key"}
    assert persisted_b.pending is True


def test_noquota_watch_restart_persists_retry_backoff_and_prevents_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_home = tmp_path / "opencode"
    project = tmp_path / "project"
    data_home.mkdir()
    project.mkdir()
    monkeypatch.setenv("OPENCODE_DATA_HOME", str(data_home))

    last_active = 1794045600.0
    target = Target(
        "session",
        "oc-1",
        "OpenCode Crash Recovery",
        provider="opencode",
        cwd=str(project),
        instance=str(data_home),
        endpoint=str(data_home / "opencode.db"),
        task_status="Error",
        last_active_at=last_active,
        send_prompt=True,
        send_goal=False,
    )

    from recharge_ai_task import opencode, session_catalog

    monkeypatch.setattr(session_catalog, "validate_session", lambda _t: target)
    monkeypatch.setattr(session_catalog, "quota_profile_matches", lambda _t, **_kw: True)
    monkeypatch.setattr(opencode, "session_limit_state", lambda *_a, **_kw: "quota")

    retry_store = RetryStore()
    delivery_results = iter([
        DeliveryResult(target, outcome=DeliveryOutcome.TEMPORARILY_WITHHELD, detail="network timeout"),
        DeliveryResult(target, outcome=DeliveryOutcome.ACCEPTED, detail="recovered", completed_actions=("prompt",)),
    ])
    attempts: list[str] = []

    def run_once(state: watch.WatchState) -> None:
        stop = watch.StopEvent()
        monkeypatch.setattr(stop, "wait", lambda _seconds=None: (stop.set(), True)[1])

        def fake_send(items, _msg, **_kw):
            attempts.append(items[0].id)
            res = next(delivery_results)
            return [res]

        monkeypatch.setattr(watch, "send_signals", fake_send)
        cfg = watch.WatchConfig(
            provider="opencode",
            desktop_targets=(target,),
            grace_seconds=0,
            poll_seconds=1,
            state=state,
        )
        watch._run_noquota_watch(cfg, stop)

    # Restart 1: transient failure persists backoff record.
    state1 = watch.WatchState()
    run_once(state1)
    assert attempts == ["oc-1"]
    rec = retry_store.get(target.key)
    assert rec is not None and rec.eligible is True and rec.attempt_count == 1
    assert rec.next_attempt_at > time.time()

    # Restart 2: immediately restarting respects persisted backoff and does not re-send.
    run_once(watch.WatchState())
    assert attempts == ["oc-1"]

    # Expire backoff and restart 3: delivery retries and succeeds.
    with closing(open_recharge_db(recharge_db_path())) as db, db:
        db.execute("UPDATE retry_records SET next_attempt_at=? WHERE target_key=?", (time.time() - 5.0, target.key))
    run_once(watch.WatchState())
    assert attempts == ["oc-1", "oc-1"]
    rec_after = retry_store.get(target.key)
    assert rec_after is not None and rec_after.eligible is False
    assert rec_after.last_outcome == DeliveryOutcome.ACCEPTED.value

    # Restart 4: accepted failure_id is never replayed.
    expected_fid = make_failure_id(target.key, last_active_at=last_active, error_signature="opencode:quota")
    assert rec_after.failure_id == expected_fid
    run_once(watch.WatchState())
    assert attempts == ["oc-1", "oc-1"]
