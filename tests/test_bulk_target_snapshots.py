"""Regression tests for bulk SQLite snapshots during target normalization."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import json
import os
import sqlite3
import time

from recharge_ai_task import delivery_policy, queued_chats
from recharge_ai_task.config import AppConfig
from recharge_ai_task.delivery_policy import (
    UsageLedger,
    clear_consumed_custom_prompts,
    effective_message,
    invalid_messages,
)
from recharge_ai_task.new_chat import NewChatRequest
from recharge_ai_task.targets import Target


def _make_target(idx: int, *, once_token: str = "", custom_prompt: str | None = None, new_chat=None) -> Target:
    kind = "new_chat" if new_chat is not None else "thread"
    return Target(
        kind=kind,
        id=f"t-{idx:03d}",
        title=f"Target {idx:03d}",
        provider="codex",
        instance="/tmp/codex",
        send_prompt=True,
        send_goal=False,
        custom_prompt=custom_prompt,
        custom_prompt_once=once_token,
        new_chat=new_chat,
    )


def _count_connects(monkeypatch, module) -> list[object]:
    real_connect = sqlite3.connect
    calls: list[object] = []

    def counting(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("database"))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(module.sqlite3, "connect", counting)
    return calls


def test_once_states_matches_once_state_across_all_statuses(tmp_path):
    db_path = tmp_path / "delivery.sqlite"
    ledger = UsageLedger(db_path)
    identity = delivery_policy.current_process_identity()

    pairs = []
    # Absent claim -> None (omitted from dict)
    pairs.append(("thread:absent", "tok-absent"))

    # Sent claim
    t_sent = _make_target(1, once_token="tok-sent", custom_prompt="Sent text")
    a_sent, _ = ledger.reserve_prompt(t_sent, None, t_sent.custom_prompt, "Default")
    ledger.finish(a_sent, "sent", "ok")
    pairs.append((t_sent.key, "tok-sent"))

    # Uncertain claim
    t_unc = _make_target(2, once_token="tok-unc", custom_prompt="Unc text")
    a_unc, _ = ledger.reserve_prompt(t_unc, None, t_unc.custom_prompt, "Default")
    ledger.finish(a_unc, "uncertain", "timeout")
    pairs.append((t_unc.key, "tok-unc"))

    # Failed claim
    t_fail = _make_target(3, once_token="tok-fail", custom_prompt="Fail text")
    a_fail, _ = ledger.reserve_prompt(t_fail, None, t_fail.custom_prompt, "Default")
    ledger.finish(a_fail, "failed", "rejected")
    pairs.append((t_fail.key, "tok-fail"))

    # Live pending claim (current process)
    t_live = _make_target(4, once_token="tok-live", custom_prompt="Live text")
    ledger.reserve_prompt(t_live, None, t_live.custom_prompt, "Default")
    pairs.append((t_live.key, "tok-live"))

    # Dead-owner pending claim (stale create time for current PID)
    t_dead = _make_target(5, once_token="tok-dead", custom_prompt="Dead text")
    with ledger.connection() as db:
        db.execute(
            "INSERT INTO attempts(target,action,state,created,owner_pid,owner_created_at) VALUES (?,'prompt','pending',?,?,?)",
            (t_dead.key, time.time(), identity.pid, (identity.created_at or time.time()) - 3600.0),
        )
        attempt_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.execute(
            "INSERT INTO custom_once(target,token,attempt,state,owner_pid,owner_created_at) VALUES (?,?,?,'pending',?,?)",
            (t_dead.key, "tok-dead", attempt_id, identity.pid, (identity.created_at or time.time()) - 3600.0),
        )
    pairs.append((t_dead.key, "tok-dead"))

    bulk = ledger.once_states(pairs + pairs[:2])
    expected = {
        (t_sent.key, "tok-sent"): "sent",
        (t_unc.key, "tok-unc"): "uncertain",
        (t_fail.key, "tok-fail"): "failed",
        (t_live.key, "tok-live"): "pending",
        (t_dead.key, "tok-dead"): "uncertain",
    }
    assert bulk == expected
    for pair in pairs:
        assert bulk.get(pair) == ledger.once_state(*pair)

    assert effective_message(t_sent, "Default", once_states=bulk) == "Default"
    assert effective_message(t_unc, "Default", once_states=bulk) == "Default"
    assert effective_message(t_live, "Default", once_states=bulk) == "Default"
    assert effective_message(t_dead, "Default", once_states=bulk) == "Default"
    assert effective_message(t_fail, "Default", once_states=bulk) == "Fail text"
    assert effective_message(_make_target(0, once_token="tok-absent", custom_prompt="Fresh"), "Default", once_states=bulk) == "Fresh"


def test_all_targets_and_invalid_messages_use_o1_sqlite_connections(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg_dir))
    work = tmp_path / "work"
    work.mkdir()
    profile = tmp_path / "codex"
    profile.mkdir()

    ledger = UsageLedger()
    targets: list[Target] = []
    # 25 regular targets with one-use prompts (half consumed)
    for i in range(25):
        t = _make_target(i, once_token=f"tok-{i:03d}", custom_prompt=f"Prompt {i}")
        if i % 2 == 0:
            attempt, _ = ledger.reserve_prompt(t, None, t.custom_prompt, "Default")
            ledger.finish(attempt, "sent", "ok")
        targets.append(t)

    # 25 queued new-chat targets (one with a dead owner checkpoint)
    req_dict = asdict(NewChatRequest("codex", str(work), "Start", profile=str(profile)))
    with closing(queued_chats._db()) as db, db:
        for i in range(25, 50):
            t = _make_target(i, once_token=f"tok-{i:03d}", custom_prompt=f"Start {i}", new_chat=req_dict)
            if i == 25:
                db.execute(
                    "INSERT INTO tasks(key,phase,actual,completed,detail,owner,owner_created_at,queued_at) VALUES (?,'creating',NULL,'[]','',?,?,?)",
                    (t.key, os.getpid(), time.time() - 3600.0, time.time()),
                )
            elif i == 26:
                actual = Target("thread", "real-026", "Started 26", provider="codex", instance=str(profile))
                db.execute(
                    "INSERT INTO tasks(key,phase,actual,completed,detail,owner,owner_created_at,queued_at) VALUES (?,'started',?,'[\"prompt\"]','ok',NULL,NULL,?)",
                    (t.key, json.dumps(actual.to_dict()), time.time()),
                )
            else:
                db.execute(
                    "INSERT INTO tasks(key,phase,actual,completed,detail,owner,owner_created_at,queued_at) VALUES (?,'queued',NULL,'[]','',NULL,NULL,?)",
                    (t.key, time.time()),
                )
            targets.append(t)

    config = AppConfig(
        desktop_targets=[t.to_dict() for t in targets],
        recipient_keys=[t.key for t in targets],
    )

    connects = _count_connects(monkeypatch, delivery_policy)
    normalized = config.all_targets()
    assert len(normalized) == 50
    # 1 connection for queued_chats snapshot + 1 dead-owner update (shared module!) + 1 once_states
    assert len(connects) <= 3, f"Expected O(1) connections in all_targets(), got {len(connects)}: {connects}"

    # Verify consumed prompts were cleared and new_chat rows hydrated identically.
    assert sum(1 for t in normalized[:25] if t.custom_prompt is None) == 13
    assert normalized[25].task_status == "Needs attention"
    assert "Worker stopped during startup" in normalized[25].status
    assert normalized[26].id == "real-026"
    assert normalized[26].kind == "thread"
    assert normalized[27].task_status == "Queued"

    # Re-run with no dead owners: exactly 2 connections total (1 queued_chats + 1 once_states).
    connects.clear()
    normalized_again = config.all_targets()
    assert len(normalized_again) == 50
    assert len(connects) == 2, f"Expected 2 connections on clean all_targets(), got {len(connects)}"

    # invalid_messages across 50 targets with one-use prompts: 1 once_states + 1 snapshot = 2 max (1 when none empty).
    connects.clear()
    assert invalid_messages(normalized_again, "", config) == [t for t in normalized_again if t.custom_prompt is None]
    assert len(connects) == 2, f"Expected 2 connections in invalid_messages(), got {len(connects)}"

    connects.clear()
    assert invalid_messages(normalized_again, "Fallback", config) == []
    assert len(connects) == 1, f"Expected 1 connection in invalid_messages() with non-empty default, got {len(connects)}"

    # clear_consumed_custom_prompts with no once tokens opens 0 connections.
    connects.clear()
    plain = [_make_target(i) for i in range(10)]
    assert clear_consumed_custom_prompts(plain) == plain
    assert connects == []
