"""Tests for monotonic revision-based change tracking across state stores (Review item 4.5)."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

import pytest

from recharge_ai_task import (
    activity,
    config,
    delivery_policy,
    followup_queue,
    queued_chats,
    session_catalog,
    tray,
    tray_control,
)
from recharge_ai_task.config import AppConfig
from recharge_ai_task.new_chat import NewChatRequest
from recharge_ai_task.storage import (
    REVISION_DOMAINS,
    RevisionSnapshot,
    RevisionTracker,
    SCHEMA_VERSION,
    bump_revision,
    clear_revision_cache,
    current_revisions,
    open_recharge_db,
    recharge_db_path,
    unified_transaction,
)
from recharge_ai_task.targets import Target


def _target(tid: str = "t-1", *, provider: str = "codex", title: str | None = None, **extra) -> Target:
    return Target(
        kind="thread" if provider == "codex" else "session",
        id=tid,
        title=f"Chat {tid}" if title is None else title,
        provider=provider,
        cwd="/tmp/repo",
        endpoint=f"/tmp/{tid}.jsonl",
        instance="/tmp/profile",
        **extra,
    )


def test_schema_v4_creates_store_revisions_and_upgrades_v3(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    db_path = recharge_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Seed a minimal v3-like database missing store_revisions and verify upgrade.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("CREATE TABLE schema_migrations (name TEXT PRIMARY KEY, applied_at REAL NOT NULL)")
        conn.execute("INSERT INTO schema_migrations(name, applied_at) VALUES ('0001_unified_schema', 1.0)")
        conn.execute("INSERT INTO schema_migrations(name, applied_at) VALUES ('0002_legacy_import', 1.0)")
        conn.execute("INSERT INTO schema_migrations(name, applied_at) VALUES ('0003_idempotency_keys', 1.0)")
        conn.execute("INSERT INTO schema_migrations(name, applied_at) VALUES ('0004_retry_records', 1.0)")
        conn.execute("PRAGMA user_version = 3")
    if os.name == "posix":
        os.chmod(db_path, 0o600)

    with closing(open_recharge_db()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert SCHEMA_VERSION == 4
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        assert "0005_store_revisions" in migrations
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "store_revisions" in tables


def test_monotonic_increments_rollback_and_cross_connection_persistence(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))

    assert current_revisions() == RevisionSnapshot()
    assert bump_revision("config") == 1
    assert bump_revision("config") == 2
    assert bump_revision("queue") == 1
    snap = current_revisions()
    assert snap.config == 2
    assert snap.queue == 1
    assert snap.inventory == 0
    assert snap.allowance == 0
    assert snap.activity == 0
    assert snap.to_dict() == {
        "config": 2,
        "inventory": 0,
        "queue": 1,
        "allowance": 0,
        "activity": 0,
    }
    assert snap.token == (2, 0, 1, 0, 0)

    # Rolled-back transaction must not advance persisted or cached revisions.
    with pytest.raises(RuntimeError, match="abort"):
        with unified_transaction() as tx:
            assert bump_revision("allowance", conn=tx) == 1
            raise RuntimeError("abort")
    assert current_revisions().allowance == 0

    # External connection write is observed via PRAGMA data_version refresh.
    with closing(sqlite3.connect(recharge_db_path(), timeout=2.0)) as ext, ext:
        ext.execute(
            "INSERT INTO store_revisions(domain, revision, updated_at) VALUES ('activity', 7, ?) "
            "ON CONFLICT(domain) DO UPDATE SET revision=7, updated_at=excluded.updated_at",
            (time.time(),),
        )
    assert current_revisions().activity == 7

    # Clearing cache simulates a fresh process reading durable store_revisions.
    clear_revision_cache()
    reloaded = current_revisions()
    assert reloaded.config == 2
    assert reloaded.queue == 1
    assert reloaded.activity == 7

    with pytest.raises(ValueError, match="Unknown revision domain"):
        bump_revision("bogus")


def test_revision_tracker_skips_unchanged_and_detects_each_domain(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))

    tracker = RevisionTracker()
    assert tracker.has_changed() is True
    assert tracker.changed_domains() == REVISION_DOMAINS
    tracker.mark_seen()
    assert tracker.has_changed() is False
    assert tracker.changed_domains() == ()

    for domain in REVISION_DOMAINS:
        others = [d for d in REVISION_DOMAINS if d != domain]
        bump_revision(domain)
        snap = tracker.current()
        assert tracker.has_changed(domain, snapshot=snap) is True
        assert tracker.has_changed(*others, snapshot=snap) is False
        assert tracker.changed_domains(snap) == (domain,)
        tracker.mark_seen(snap)
        assert tracker.has_changed(snapshot=snap) is False

    with pytest.raises(ValueError, match="Unknown revision domain"):
        tracker.has_changed("invalid_domain")


def test_persist_if_exists_and_readonly_fallback(tmp_path: Path, monkeypatch) -> None:
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    assert not (empty_root / "recharge.sqlite").exists()
    assert bump_revision("inventory", root=empty_root, persist_if_exists=True) == 1
    assert bump_revision("inventory", root=empty_root, persist_if_exists=True) == 2
    assert not (empty_root / "recharge.sqlite").exists()
    assert current_revisions(empty_root).inventory == 2

    if os.name == "posix":
        ro_root = tmp_path / "ro"
        ro_root.mkdir()
        db_file = ro_root / "recharge.sqlite"
        assert bump_revision("config", root=ro_root) == 1
        os.chmod(db_file, stat.S_IRUSR)
        try:
            # SQLite writes may succeed for owner depending on FS; test fallback directly via monkeypatch.
            pass
        finally:
            os.chmod(db_file, stat.S_IRUSR | stat.S_IWUSR)

    fail_root = tmp_path / "fail"
    fail_root.mkdir()
    bump_revision("config", root=fail_root)
    import recharge_ai_task.storage.revisions as rev_mod

    def _fail_tx(_path=None, **_kw):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(rev_mod, "unified_transaction", _fail_tx)
    assert bump_revision("config", root=fail_root) == 2
    assert bump_revision("config", root=fail_root) == 3
    assert current_revisions(fail_root).config == 3


def test_config_save_and_update_bump_config_revision(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))

    base = current_revisions()
    AppConfig(poll_seconds=20).save()
    after_save = current_revisions()
    assert after_save.config == base.config + 1
    assert base.changed_domains(after_save) == ("config",)

    AppConfig.update(poll_seconds=25)
    after_update = current_revisions()
    assert after_update.config == after_save.config + 1

    def _fail_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(config.os, "replace", _fail_replace)
    with pytest.raises(OSError, match="disk full"):
        AppConfig(poll_seconds=30).save()
    assert current_revisions().config == after_update.config


def test_queue_allowance_activity_and_inventory_mutations_bump_domains(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    target = _target("thread-q1")

    # Follow-up queue mutations bump "queue".
    r0 = current_revisions()
    first = followup_queue.add_followup(target, kind="message", text="first")
    second = followup_queue.add_followup(target, kind="message", text="second")
    r1 = current_revisions()
    assert r1.queue >= r0.queue + 2
    assert r0.changed_domains(r1) == ("queue",)

    followup_queue.update_followup(first.id, target, text="first updated")
    r2 = current_revisions()
    assert r2.queue > r1.queue

    assert followup_queue.move_followup(second.id, -1) is True
    r3 = current_revisions()
    assert r3.queue > r2.queue

    assert followup_queue.delete_followup(second.id) is True
    r4 = current_revisions()
    assert r4.queue > r3.queue

    followup_queue._finish_item(first.id, status="failed", detail="nope")
    r5 = current_revisions()
    assert r5.queue > r4.queue

    followup_queue.requeue_followup(first.id)
    r6 = current_revisions()
    assert r6.queue > r5.queue

    followup_queue._finish_item(first.id, status="sent", detail="ok")
    r7 = current_revisions()
    assert followup_queue.clear_finished(target.key) == 1
    r8 = current_revisions()
    assert r8.queue > r7.queue

    # Queued new-chat insertion bumps "queue" (and "config" via AppConfig.update).
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    queued_chats.queue_chat(NewChatRequest(provider="opencode", cwd=str(proj_dir), message="Hello"))
    r9 = current_revisions()
    assert r9.queue > r8.queue
    assert r9.config > r8.config

    # UsageLedger mutations bump "allowance".
    ledger = delivery_policy.UsageLedger()
    attempt = ledger.reserve(target.key, "prompt", 5)
    r10 = current_revisions()
    assert r10.allowance > r9.allowance
    ledger.finish(attempt, "sent", "ok")
    r11 = current_revisions()
    assert r11.allowance > r10.allowance

    once_target = _target("thread-once", custom_prompt="once text", custom_prompt_once="tok-1")
    once_attempt, _text = ledger.reserve_prompt(once_target, 5, "once text", "default")
    r12 = current_revisions()
    assert r12.allowance > r11.allowance
    ledger.finish(once_attempt, "sent", "ok")
    ledger.reset([target.key, once_target.key])
    r13 = current_revisions()
    assert r13.allowance > r12.allowance

    # ActivityLog.record bumps "activity".
    activity.ActivityLog().record(target, "manual", "prompt", "accepted", "done", "hi")
    r14 = current_revisions()
    assert r14.activity == r13.activity + 1

    # session_catalog.record_inventory_refresh bumps "inventory" only when snapshot changes.
    inv_a = [_target("sess-1", provider="claude", title="One")]
    inv_b = [_target("sess-1", provider="claude", title="One updated")]
    assert session_catalog.record_inventory_refresh(inv_a, scope="claude") is not None
    r15 = current_revisions()
    assert r15.inventory == r14.inventory + 1
    assert session_catalog.record_inventory_refresh(inv_a, scope="claude") is None
    assert current_revisions().inventory == r15.inventory
    assert session_catalog.record_inventory_refresh(inv_b, scope="claude") is not None
    assert current_revisions().inventory == r15.inventory + 1


def test_tray_status_includes_compact_revision_metadata_and_skips_redundant_loads(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    AppConfig(desktop_targets=[_target("t-ipc").to_dict()]).save()
    monkeypatch.setattr(tray, "is_autostart_enabled", lambda: False)

    app = tray.TrayApp()
    load_calls = 0
    real_load = AppConfig.load

    def _counting_load():
        nonlocal load_calls
        load_calls += 1
        return real_load()

    monkeypatch.setattr(tray.AppConfig, "load", staticmethod(_counting_load))

    server = tray_control.ControlServer(app.control)
    server.start()
    try:
        first = tray_control.request("status")
        assert first["protocol_version"] == tray_control.PROTOCOL_VERSION == 2
        assert first["settings_revision"] == current_revisions().config
        assert first["revisions"] == current_revisions().to_dict()
        assert load_calls == 1

        payload_bytes = len(json.dumps({"status": first}).encode("utf-8") + b"\n")
        assert payload_bytes < 4096
        meta_bytes = len(
            json.dumps(tray_control.status_revision_metadata()).encode("utf-8")
        )
        assert meta_bytes < 256

        # Unchanged poll skips AppConfig.load completely.
        second = tray_control.request("status")
        assert second["settings_revision"] == first["settings_revision"]
        assert load_calls == 1

        # A config mutation bumps settings_revision and triggers a reload.
        AppConfig.update(poll_seconds=42)
        before_reload = load_calls
        third = tray_control.request("status")
        assert third["settings_revision"] == first["settings_revision"] + 1
        assert third["revisions"]["config"] == third["settings_revision"]
        assert load_calls == before_reload + 1
    finally:
        server.close()
