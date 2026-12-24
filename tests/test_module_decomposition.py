"""Focused unit tests for decomposed acp_delivery, catalog_cache, and followup_store modules."""
from __future__ import annotations

from collections import OrderedDict
import io
import json
import threading
import time
from types import SimpleNamespace

import pytest

from recharge_ai_task import (
    acp_delivery,
    catalog_cache,
    followup_queue,
    followup_store,
    session_catalog,
    session_delivery,
)
from recharge_ai_task.domain.errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    ProviderUnavailable,
)
from recharge_ai_task.domain.timeouts import HEADLESS_SESSION_TIMEOUTS
from recharge_ai_task.scheduler.dependencies import DependencyKind, StepCondition
from recharge_ai_task.storage.database import open_recharge_db
from recharge_ai_task.storage.revisions import current_revisions
from recharge_ai_task.targets import Target


def _codex_target(thread_id: str = "thread-1", profile: str = "/tmp/codex-home") -> Target:
    return Target(
        kind="thread",
        id=thread_id,
        title="Test thread",
        instance=profile,
        cwd="/tmp/repo",
        provider="codex",
    )


def _antigravity_target(tmp_path) -> Target:
    conv_id = "11111111-1111-1111-1111-111111111111"
    return Target(
        kind="session",
        id=conv_id,
        title="Desktop chat",
        instance=str(tmp_path / "antigravity"),
        endpoint=str(tmp_path / f"{conv_id}.db"),
        cwd=str(tmp_path),
        provider="antigravity",
    )


# ---------------------------------------------------------------------------
# acp_delivery unit tests & session_delivery facade parity
# ---------------------------------------------------------------------------

def test_acp_jsonrpc_framing_and_error_detail():
    line = acp_delivery.format_jsonrpc_line({"jsonrpc": "2.0", "id": 1, "msg": "hi ✓"})
    assert line.endswith("\n")
    assert "✓" in line
    assert acp_delivery.parse_jsonrpc_line(line) == {"jsonrpc": "2.0", "id": 1, "msg": "hi ✓"}
    assert acp_delivery.parse_jsonrpc_line("banner text\n") is None
    assert acp_delivery.parse_jsonrpc_line("{broken\n") is None
    assert acp_delivery.parse_jsonrpc_line("[1, 2, 3]\n") is None

    assert acp_delivery.jsonrpc_error_detail({"error": {"message": "bad req"}}) == "bad req"
    assert acp_delivery.jsonrpc_error_detail({"error": "raw failure"}) == "raw failure"
    assert acp_delivery.jsonrpc_error_detail({"error": {}}, default="fallback") == "fallback"


def test_acp_permission_response_rejects_once_or_cancels():
    reply = acp_delivery.acp_permission_response(
        9,
        {"options": [{"kind": "allow_always", "optionId": "allow"}, {"kind": "reject_once", "optionId": "deny"}]},
    )
    assert reply == {"jsonrpc": "2.0", "id": 9, "result": {"outcome": {"outcome": "selected", "optionId": "deny"}}}

    fallback = acp_delivery.acp_permission_response(10, {"options": [{"kind": "allow_once", "optionId": "ok"}]})
    assert fallback == {"jsonrpc": "2.0", "id": 10, "result": {"outcome": {"outcome": "cancelled"}}}


def test_acp_handle_message_permission_update_and_close():
    sent: list[dict] = []
    closed = []
    output = io.StringIO()
    state = acp_delivery.ACPSessionState(
        write_line=lambda line: sent.append(json.loads(line)),
        close_input=lambda: closed.append(True),
    )

    acp_delivery.handle_acp_message(
        {"jsonrpc": "2.0", "id": 7, "method": "session/request_permission", "params": {"options": []}},
        session_id="s-1",
        state=state,
        output=output,
    )
    assert sent[-1]["id"] == 7
    assert "recharge_acp_reply" in output.getvalue()

    acp_delivery.handle_acp_message(
        {"jsonrpc": "2.0", "id": 8, "method": "unknown/method"},
        session_id="s-1",
        state=state,
        output=output,
    )
    assert sent[-1]["error"]["code"] == -32601

    # Update before prompt_sent must not mark accepted.
    acp_delivery.handle_acp_message(
        {"method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk"}}},
        session_id="s-1",
        state=state,
        output=output,
    )
    assert state.accepted is False

    # Stop reason cancelled before acceptance records prompt_error and closes session.
    state.prompt_sent = True
    acp_delivery.handle_acp_message(
        {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "cancelled"}},
        session_id="s-1",
        state=state,
        output=output,
    )
    assert "cancelled" in state.prompt_error
    assert sent[-1] == {"jsonrpc": "2.0", "id": 4, "method": "session/close", "params": {"sessionId": "s-1"}}
    assert closed == [True]


def test_acp_handle_message_accepts_on_update_and_end_turn():
    sent: list[dict] = []
    state = acp_delivery.ACPSessionState(write_line=lambda line: sent.append(json.loads(line)))
    state.prompt_sent = True
    acp_delivery.handle_acp_message(
        {"method": "session/update", "params": {"update": {"sessionUpdate": "tool_call"}}},
        session_id="s-2",
        state=state,
        output=io.StringIO(),
    )
    assert state.accepted is True
    assert state.prompt_error == ""


def test_acp_handshake_and_optional_mode_switch(tmp_path, monkeypatch):
    from recharge_ai_task import antigravity

    monkeypatch.setattr(antigravity, "antigravity_permission_mode", lambda: "auto_edit")
    fresh = _antigravity_target(tmp_path)
    sent: list[dict] = []
    state: acp_delivery.ACPSessionState

    def fake_write(line: str):
        payload = json.loads(line)
        sent.append(payload)
        rid = payload["id"]
        with state.cond:
            if rid == 2:
                state.responses[rid] = {
                    "id": rid,
                    "result": {"modes": {"currentModeId": "default", "availableModes": [{"id": "auto_edit"}]}},
                }
            else:
                state.responses[rid] = {"id": rid, "result": {}}
            state.cond.notify_all()

    state = acp_delivery.ACPSessionState(write_line=fake_write)
    acp_delivery.run_acp_handshake(state, fresh, str(tmp_path), deadline=time.monotonic() + 5, filename="acp.log")
    assert [m["method"] for m in sent] == ["initialize", "session/resume", "session/set_mode"]
    assert sent[2]["params"]["modeId"] == "auto_edit"


def test_acp_submit_prompt_outcomes(tmp_path):
    fresh = _antigravity_target(tmp_path)
    proc = SimpleNamespace(stdin=None, poll=lambda: 0, terminate=lambda: None, wait=lambda timeout=None: 0, kill=lambda: None)

    # Send failure -> ProviderUnavailable
    def fail_write(_line: str):
        raise OSError("broken pipe")

    state = acp_delivery.ACPSessionState(write_line=fail_write)
    with pytest.raises(ProviderUnavailable):
        acp_delivery.submit_acp_prompt_and_wait(
            proc, state, fresh, "hello", deadline=time.monotonic() + 2, filename="acp.log", before_steps=0,
            user_input_count_fn=lambda _p: 0,
        )

    # Prompt error with no new user step -> DefinitiveRejection
    state = acp_delivery.ACPSessionState(write_line=lambda _line: None)
    state.prompt_error = "rejected"
    with pytest.raises(DefinitiveRejection):
        acp_delivery.submit_acp_prompt_and_wait(
            proc, state, fresh, "hello", deadline=time.monotonic() + 2, filename="acp.log", before_steps=1,
            user_input_count_fn=lambda _p: 1,
        )

    # Prompt error after DB recorded user step -> DeliveryUncertain
    state = acp_delivery.ACPSessionState(write_line=lambda _line: None)
    state.prompt_error = "boom"
    with pytest.raises(DeliveryUncertain):
        acp_delivery.submit_acp_prompt_and_wait(
            proc, state, fresh, "hello", deadline=time.monotonic() + 2, filename="acp.log", before_steps=1,
            user_input_count_fn=lambda _p: 2,
        )

    # Timeout -> DeliveryUncertain
    state = acp_delivery.ACPSessionState(write_line=lambda _line: None)
    with pytest.raises(DeliveryUncertain):
        acp_delivery.submit_acp_prompt_and_wait(
            proc, state, fresh, "hello", deadline=time.monotonic() - 0.1, filename="acp.log", before_steps=0,
            user_input_count_fn=lambda _p: 0,
        )


def test_session_delivery_reexports_acp_delivery():
    assert session_delivery._ACP_ACCEPT_UPDATES is acp_delivery.ACP_ACCEPT_UPDATES
    assert session_delivery._acp_permission_response is acp_delivery.acp_permission_response
    assert session_delivery.antigravity_acp_command is acp_delivery.antigravity_acp_command
    assert session_delivery._sqlite_user_input_count is acp_delivery.sqlite_user_input_count
    assert session_delivery._antigravity_delivery_snapshot is acp_delivery.antigravity_delivery_snapshot
    assert session_delivery._antigravity_delivery_confirmed is acp_delivery.antigravity_delivery_confirmed
    assert session_delivery._terminate_process is acp_delivery.terminate_process
    import inspect
    assert inspect.signature(session_delivery._continue_antigravity_acp).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.admission


# ---------------------------------------------------------------------------
# catalog_cache unit tests & session_catalog facade parity
# ---------------------------------------------------------------------------

def test_bounded_lru_cache_eviction_and_signatures():
    cache = catalog_cache.BoundedLRUCache(max_entries=2)
    assert cache.get("a", (1,)) == (False, None)
    cache.set("a", (1,), "val-a")
    cache.set("b", (1,), "val-b")
    assert len(cache) == 2

    # Signature mismatch is a miss.
    assert cache.get("a", (2,)) == (False, None)
    # Valid hit refreshes recency of "a" so "b" is evicted next.
    assert cache.get("a", (1,)) == (True, "val-a")
    cache.set("c", (1,), "val-c")
    assert cache.get("b", (1,)) == (False, None)
    assert cache.get("a", (1,)) == (True, "val-a")
    assert cache.get("c", (1,)) == (True, "val-c")
    cache.clear()
    assert len(cache) == 0


def test_build_index_signature_claude_and_muse():
    assert catalog_cache.build_index_signature("claude", claude_index=None) is None
    sig = catalog_cache.build_index_signature(
        "claude",
        claude_index={"customTitle": "T", "summary": "S", "firstPrompt": "P", "projectPath": "/r", "modified": "m"},
    )
    assert sig == ("T", "S", "P", "/r", "m")
    muse_sig = catalog_cache.build_index_signature("muse", muse_index={"title": "MT", "workspace_root": "/w"})
    assert isinstance(muse_sig, tuple) and len(muse_sig) == 11
    assert catalog_cache.build_index_signature("other", claude_index={"customTitle": "T"}) is None


def test_read_transcript_records_reads_head_and_tail_only(tmp_path):
    transcript = tmp_path / "session.jsonl"
    head_rec = json.dumps({"pos": "head"}) + "\n"
    middle_rec = json.dumps({"pos": "middle", "pad": "x" * 1024}) + "\n"
    tail_rec = json.dumps({"pos": "tail"}) + "\n"
    transcript.write_text(head_rec + middle_rec + tail_rec + "{partial", encoding="utf-8")

    records = list(catalog_cache.read_transcript_records(transcript, chunk_bytes=128))
    positions = [r.get("pos") for r in records]
    assert "head" in positions
    assert "tail" in positions
    assert "middle" not in positions


def test_inventory_refresh_deduplicates_unchanged_snapshots(tmp_path):
    open_recharge_db(tmp_path / "recharge.sqlite").close()
    fingerprints: dict = {}
    lock = threading.Lock()
    t1 = _codex_target("t1", str(tmp_path))
    t2 = Target(kind="thread", id="t1", title="Renamed", instance=str(tmp_path), cwd="/tmp/repo", provider="codex")

    rev1 = catalog_cache.record_inventory_refresh([t1], scope="codex", root=tmp_path, fingerprints=fingerprints, lock=lock)
    assert isinstance(rev1, int)
    rev_same = catalog_cache.record_inventory_refresh([t1], scope="codex", root=tmp_path, fingerprints=fingerprints, lock=lock)
    assert rev_same is None
    rev2 = catalog_cache.record_inventory_refresh([t2], scope="codex", root=tmp_path, fingerprints=fingerprints, lock=lock)
    assert isinstance(rev2, int) and rev2 > rev1
    assert current_revisions(root=tmp_path).inventory == rev2


def test_session_catalog_reexports_catalog_cache():
    assert isinstance(session_catalog._cache, OrderedDict)
    assert session_catalog._CACHE_MAX_ENTRIES == catalog_cache.CACHE_MAX_ENTRIES
    assert session_catalog._INVENTORY_FP_MAX == catalog_cache.INVENTORY_FP_MAX
    assert session_catalog._inventory_fingerprint is catalog_cache.inventory_fingerprint
    assert session_catalog._inventory_root is catalog_cache.inventory_root


# ---------------------------------------------------------------------------
# followup_store unit tests & followup_queue facade parity
# ---------------------------------------------------------------------------

def test_followup_store_crud_ordering_and_cycle_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path))
    target = _codex_target("t-store", str(tmp_path))

    first = followup_store.add_followup(target, kind="message", text="Step 1")
    second = followup_store.add_followup(
        target,
        kind="message",
        text="Step 2",
        conditions=[StepCondition(kind=DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=first.id)],
    )
    assert followup_store.pending_counts() == {target.key: 2}
    assert followup_store.pending_target_keys() == {target.key}
    assert followup_store.has_pending_followups(target.key) is True
    assert [i.id for i in followup_store.list_followups(target.key)] == [first.id, second.id]

    assert followup_store.move_followup(second.id, -1) is True
    assert [i.id for i in followup_store.list_followups(target.key)] == [second.id, first.id]

    with pytest.raises(ValueError, match="Circular"):
        followup_store.update_followup(
            first.id,
            target,
            conditions=[StepCondition(kind=DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=second.id)],
        )

    updated = followup_store.update_followup(first.id, target, text="Step 1 edited")
    assert updated.text == "Step 1 edited"

    followup_store.finish_item(first.id, status="failed", detail="err")
    assert followup_store.requeue_followup(first.id).status == "queued"

    followup_store.finish_item(first.id, status="native_queued", native_id="nat-1")
    assert followup_store.delete_followup(first.id) is False
    assert followup_store.stop_tracking_followup(first.id) is True
    assert followup_store.get_followup(first.id) is None

    followup_store.finish_item(second.id, status="sent", detail="ok", dispatched=True)
    assert followup_store.last_dispatched_at(target.key) is not None
    assert followup_store.clear_finished(target.key) == 1
    assert followup_store.list_followups(target.key) == []


def test_followup_store_normalizes_and_rejects_invalid_fields(tmp_path):
    target = _codex_target("t-norm", str(tmp_path))
    with pytest.raises(ValueError, match="empty"):
        followup_store.normalize_fields(target, kind="message", text="   ", trigger="after_turn", delivery_mode="auto")
    with pytest.raises(ValueError, match="NUL"):
        followup_store.normalize_fields(target, kind="message", text="hi\0there", trigger="after_turn", delivery_mode="auto")
    assert followup_store.normalize_fields(target, kind="message", text="go", trigger="after_turn", delivery_mode="auto")[3] == "native"
    assert followup_store.normalize_fields(target, kind="goal", text="ship", trigger="after_goal", delivery_mode="native")[3] == "watched"


def test_followup_queue_reexports_followup_store():
    for name in (
        "QueueCapability",
        "FollowUpItem",
        "DispatchOutcome",
        "VALID_KINDS",
        "VALID_TRIGGERS",
        "VALID_DELIVERY_MODES",
        "VALID_STATUSES",
        "ACTIVE_STATUSES",
        "STOP_TRACKING_STATUSES",
        "provider_queue_capability",
        "list_followups",
        "get_followup",
        "pending_counts",
        "pending_target_keys",
        "has_pending_followups",
        "add_followup",
        "update_followup",
        "requeue_followup",
        "move_followup",
        "delete_followup",
        "stop_tracking_followup",
        "clear_finished",
    ):
        assert getattr(followup_queue, name) is getattr(followup_store, name), name
    assert followup_queue._db_path is followup_store.db_path
    assert followup_queue._finish_item is followup_store.finish_item
    assert followup_queue._claim_item is followup_store.claim_item
    assert followup_queue._last_dispatched_at is followup_store.last_dispatched_at
    assert followup_queue._SCHEMA_VERSION == followup_store._SCHEMA_VERSION
