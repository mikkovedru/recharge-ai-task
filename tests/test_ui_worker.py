"""Focused unit and GTK integration tests for ui_worker.StorageWorker."""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from types import MappingProxyType

import pytest

from recharge_ai_task import followup_store
from recharge_ai_task.activity import ActivityLog
from recharge_ai_task.delivery_policy import UsageLedger
from recharge_ai_task.storage.database import open_recharge_db
from recharge_ai_task.targets import Target
from recharge_ai_task.ui_worker import (
    RecipientStorageSnapshot,
    StorageWorker,
    TargetStorageSnapshot,
    load_recipient_cache_bundle,
    load_recipient_storage_snapshot,
    load_target_storage_snapshot,
)


def _codex_target(tmp_path, thread_id: str = "t-worker") -> Target:
    return Target(
        kind="thread",
        id=thread_id,
        title="Worker test",
        instance=str(tmp_path / "codex"),
        cwd=str(tmp_path),
        provider="codex",
        custom_prompt="Custom",
        custom_prompt_once="tok-1",
    )


def test_storage_worker_runs_off_main_thread_and_shuts_down_cleanly():
    main_tid = threading.get_ident()
    seen_tids: list[int] = []
    delivered: list[str] = []

    worker = StorageWorker(schedule_ui=lambda cb: cb(), name="test-storage-worker-1")
    worker.submit("k1", lambda: (seen_tids.append(threading.get_ident()) or "ok"), delivered.append)
    assert worker.flush(timeout=2.0) is True
    assert delivered == ["ok"]
    assert seen_tids and seen_tids[0] != main_tid

    worker.shutdown(wait=True, timeout=2.0)
    assert worker.is_alive() is False
    assert not any(t.name == "test-storage-worker-1" and t.is_alive() for t in threading.enumerate())


def test_storage_worker_coalesces_pending_jobs_and_drops_stale_generations():
    gate = threading.Event()
    started_first = threading.Event()
    executed: list[str] = []
    delivered: list[str] = []

    worker = StorageWorker(schedule_ui=lambda cb: cb(), name="test-storage-worker-coalesce")
    try:
        def first():
            started_first.set()
            gate.wait(timeout=2.0)
            executed.append("first")
            return "first"

        g1 = worker.submit("refresh", first, delivered.append)
        assert started_first.wait(timeout=2.0)
        # While "first" is running, queue "second" then "third" under the same key.
        g2 = worker.submit("refresh", lambda: (executed.append("second") or "second"), delivered.append)
        g3 = worker.submit("refresh", lambda: (executed.append("third") or "third"), delivered.append)
        assert g1 < g2 < g3
        assert worker.pending_count() == 1
        gate.set()
        assert worker.flush(timeout=2.0) is True
        # "second" was coalesced away; "first" was stale and dropped before on_done.
        assert "second" not in executed
        assert executed == ["first", "third"]
        assert delivered == ["third"]
    finally:
        gate.set()
        worker.shutdown(wait=True, timeout=2.0)


def test_storage_worker_drops_result_superseded_before_ui_callback_runs():
    pending_ui: list = []
    delivered: list[str] = []
    worker = StorageWorker(schedule_ui=pending_ui.append, name="test-storage-worker-ui-drop")
    try:
        worker.submit("snap", lambda: "old", delivered.append)
        assert worker.flush(timeout=2.0) is True
        assert len(pending_ui) == 1

        # Supersede before the UI main loop executes the queued callback.
        worker.submit("snap", lambda: "new", delivered.append)
        assert worker.flush(timeout=2.0) is True
        for cb in list(pending_ui):
            cb()
        assert delivered == ["new"]
    finally:
        worker.shutdown(wait=True, timeout=2.0)


def test_storage_worker_does_not_block_caller_during_sqlite_exclusive_lock(tmp_path):
    db_file = tmp_path / "recharge.sqlite"
    open_recharge_db(db_file).close()

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_exclusive_lock():
        lock_conn = sqlite3.connect(str(db_file), timeout=5.0, isolation_level=None)
        try:
            lock_conn.execute("BEGIN EXCLUSIVE")
            lock_acquired.set()
            release_lock.wait(timeout=1.0)
            lock_conn.execute("ROLLBACK")
        finally:
            lock_conn.close()

    locker = threading.Thread(target=hold_exclusive_lock, daemon=True)
    locker.start()
    assert lock_acquired.wait(timeout=2.0)

    delivered: list[TargetStorageSnapshot] = []
    worker = StorageWorker(schedule_ui=lambda cb: cb(), name="test-storage-worker-lock")
    try:
        t0 = time.monotonic()
        worker.submit(
            "target_storage",
            lambda: load_target_storage_snapshot([], generation=7, root=tmp_path),
            delivered.append,
        )
        submit_elapsed = time.monotonic() - t0
        assert submit_elapsed < 0.05, f"Caller blocked for {submit_elapsed:.3f}s"

        time.sleep(0.2)
        release_lock.set()
        locker.join(timeout=2.0)
        assert worker.flush(timeout=3.0) is True
        assert len(delivered) == 1
        assert delivered[0].generation == 7
    finally:
        release_lock.set()
        locker.join(timeout=2.0)
        worker.shutdown(wait=True, timeout=2.0)


def test_snapshot_loaders_return_immutable_snapshots(tmp_path):
    target = _codex_target(tmp_path)
    followup_store.add_followup(target, kind="message", text="Queued item")
    ActivityLog().record(target, "manual", "prompt", "accepted", "ok")
    ledger = UsageLedger()
    attempt_id, _msg = ledger.reserve_prompt(target, None, "Custom", "Default")
    ledger.finish(attempt_id, "accepted", "ok")

    target_snap = load_target_storage_snapshot(
        [target.key],
        generation=3,
        once_pairs=[(target.key, "tok-1")],
        root=tmp_path,
    )
    assert isinstance(target_snap, TargetStorageSnapshot)
    assert target_snap.generation == 3
    assert isinstance(target_snap.followup_counts, MappingProxyType)
    assert target_snap.followup_counts[target.key]["count"] == 1
    assert isinstance(target_snap.one_use_states, MappingProxyType)
    assert target_snap.one_use_states[target.key] == "accepted"
    assert isinstance(target_snap.activity_rows, tuple) and len(target_snap.activity_rows) == 1
    with pytest.raises(TypeError):
        target_snap.followup_counts["x"] = {}  # type: ignore[index]

    rec_snap = load_recipient_storage_snapshot(target.key, generation=4, once_token="tok-1", root=tmp_path)
    assert isinstance(rec_snap, RecipientStorageSnapshot)
    assert rec_snap.generation == 4
    assert rec_snap.target_key == target.key
    assert isinstance(rec_snap.followups, tuple) and len(rec_snap.followups) == 1
    assert rec_snap.one_use_state == "accepted"
    assert isinstance(rec_snap.activity_rows, tuple) and len(rec_snap.activity_rows) == 1

    bundle = load_recipient_cache_bundle(generation=5, target_key=target.key, once_pairs=[(target.key, "tok-1")], root=tmp_path)
    assert bundle["generation"] == 5
    assert bundle["recipient_snapshot"].target_key == target.key
    assert target.key in bundle["followups_by_key"]


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_target_picker_and_recipient_panel_refresh_via_storage_worker():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
from recharge_ai_task import followup_queue as fq
target_ui.discover_targets = lambda: Inventory([a, b])
w = make()
p = w.recipient_panel
try:
    assert w.storage_worker is p.storage_worker
    fq.add_followup(a, kind="message", text="Async snapshot item")
    t0 = time.monotonic()
    w.request_storage_refresh(force=True)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.05, f"request_storage_refresh blocked for {elapsed:.3f}s"
    assert w.flush_storage_worker(timeout=2.0) is True
    pump(w)
    assert p.flush_storage_worker(timeout=2.0) is True
    pump(w)
    assert w._followup_counts.get(a.key) == 1
    assert a.key in p._cached_followups_by_key
    assert p.rows[a.key].followup_box.get_visible()
    assert "Async snapshot item" in p.rows[a.key].followup_items_label.get_text()
finally:
    w.destroy()
assert w.storage_worker._closed is True
''')
