"""Tests for unified WAL-mode recharge.sqlite storage and legacy migration (Review item 5.1)."""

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
    fs_security,
    pings,
    projects,
    queued_chats,
    watch_state,
)
from recharge_ai_task.config import AppConfig
from recharge_ai_task.storage import (
    SCHEMA_VERSION,
    open_recharge_db,
    recharge_db_path,
    unified_transaction,
)
from recharge_ai_task.targets import Target


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_fresh_unified_db_uses_wal_private_mode_and_migrations(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))

    db_path = recharge_db_path()
    assert db_path == cfg / "recharge.sqlite"
    with closing(open_recharge_db()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        assert {"0001_unified_schema", "0002_legacy_import"}.issubset(migrations)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {
            "schema_migrations",
            "activity",
            "attempts",
            "custom_once",
            "followups",
            "tasks",
            "pings",
            "workspaces",
            "aliases",
            "watch_state",
            "quota_observations",
        }.issubset(tables)

    assert _mode(cfg) == 0o700
    assert _mode(db_path) == 0o600
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            assert _mode(sidecar) == 0o600


def test_legacy_stores_migrate_once_without_loss_or_duplication(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))

    # Populate all legacy SQLite stores (including older schemas missing newer columns).
    with closing(sqlite3.connect(cfg / "delivery.sqlite")) as db, db:
        db.execute(
            "CREATE TABLE activity (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL, "
            "title TEXT NOT NULL, source TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL, "
            "detail TEXT NOT NULL, message TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO activity(id,created,title,source,action,status,detail,message) "
            "VALUES (7, 100.0, 'Legacy Chat', 'manual', 'prompt', 'accepted', 'ok', 'hello')"
        )
        db.execute(
            "CREATE TABLE attempts (id INTEGER PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL, "
            "state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL)"
        )
        db.execute("INSERT INTO attempts VALUES (11, 't-legacy', 'prompt', 'sent', 'done', 101.0)")
        db.execute(
            "CREATE TABLE custom_once (target TEXT NOT NULL, token TEXT NOT NULL, attempt INTEGER NOT NULL, "
            "state TEXT NOT NULL, owner_pid INTEGER, PRIMARY KEY(target, token))"
        )
        db.execute("INSERT INTO custom_once VALUES ('t-legacy', 'tok-1', 11, 'sent', NULL)")

    with closing(sqlite3.connect(cfg / "followups.sqlite")) as db, db:
        db.execute("""CREATE TABLE followups (
            id TEXT PRIMARY KEY, target_key TEXT NOT NULL, provider TEXT NOT NULL,
            kind TEXT NOT NULL, trigger TEXT NOT NULL, text TEXT NOT NULL,
            delivery_mode TEXT NOT NULL, position INTEGER NOT NULL, status TEXT NOT NULL,
            native_id TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL, dispatched_at REAL,
            owner_pid INTEGER
        )""")
        db.execute(
            "INSERT INTO followups VALUES ('f-1','t-legacy','codex','message','after_turn','next','watched',0,'queued','','',102.0,102.0,NULL,NULL)"
        )

    with closing(sqlite3.connect(cfg / "new-chats.sqlite")) as db, db:
        db.execute(
            "CREATE TABLE tasks (key TEXT PRIMARY KEY, phase TEXT NOT NULL, actual TEXT, "
            "completed TEXT NOT NULL DEFAULT '[]', detail TEXT NOT NULL DEFAULT '', owner INTEGER)"
        )
        db.execute("INSERT INTO tasks VALUES ('task-1','queued',NULL,'[]','waiting',NULL)")

    with closing(sqlite3.connect(cfg / "pings.sqlite")) as db, db:
        db.execute(pings._SCHEMA)
        db.execute(
            "INSERT INTO pings(id,provider,label,mode,enabled,color,schedule_kind,time_of_day,weekdays,once_at,"
            "active_hours_enabled,active_start,active_end,delay_seconds,skip_if_active,message,model,effort,"
            "profile,quota_group,created_at,updated_at,last_ping_at,last_status,last_detail,next_run_at,"
            "ping_count,consecutive_errors) "
            "VALUES ('p-1','codex','Morning','auto_weekly',1,'#1a73e8','weekly','08:00','[0]','',"
            "0,'07:00','23:00',15,1,'ok','','','','',103.0,103.0,NULL,'','',NULL,0,0)"
        )

    with closing(sqlite3.connect(cfg / "projects.sqlite")) as db, db:
        db.execute("CREATE TABLE workspaces (id TEXT PRIMARY KEY, provider TEXT, name TEXT, cwd TEXT)")
        db.execute("CREATE TABLE aliases (profile TEXT, legacy TEXT, native TEXT, PRIMARY KEY(profile, legacy))")
        db.execute("INSERT INTO workspaces VALUES ('w-1','claude','Demo','/tmp/demo')")
        db.execute("INSERT INTO aliases VALUES ('prof-a','old-id','new-id')")

    ws_file = cfg / "watch-state-desktop-codex-0123456789abcdef.json"
    ws_file.write_text(json.dumps({"pending": True, "delivered": ["t-legacy"]}), encoding="utf-8")

    # Opening unified DB migrates all legacy records once and keeps legacy files intact.
    with closing(open_recharge_db()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM activity").fetchone()[0] == 1
        assert conn.execute("SELECT title, provider FROM activity WHERE id=7").fetchone()[:] == ("Legacy Chat", "")
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM custom_once").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM pings").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0] == 1
        ws_row = conn.execute(
            "SELECT mode, provider, profile, payload_json FROM watch_state"
        ).fetchone()
        assert ws_row is not None
        assert (ws_row["mode"], ws_row["provider"], ws_row["profile"]) == ("desktop", "codex", "legacy:0123456789abcdef")
        assert json.loads(ws_row["payload_json"]) == {"pending": True, "delivered": ["t-legacy"]}

    # Legacy files remain on disk untouched.
    for filename in ("delivery.sqlite", "followups.sqlite", "new-chats.sqlite", "pings.sqlite", "projects.sqlite"):
        assert (cfg / filename).is_file()
    assert ws_file.is_file()

    # Clearing init cache and re-opening does not duplicate migrated rows.
    with fs_security._INIT_CACHE_LOCK:
        fs_security._INITIALIZED_SQLITE.clear()
    with closing(open_recharge_db()) as conn:
        for table in ("activity", "attempts", "custom_once", "followups", "tasks", "pings", "workspaces", "aliases", "watch_state"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1


def test_cross_store_operations_share_unified_db_and_rollback_atomically(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    target = Target("thread", "t1", "Chat 1", provider="codex", instance=str(tmp_path / "codex"))

    ledger = delivery_policy.UsageLedger()
    act = activity.ActivityLog()
    ping_store = pings.PingStore()
    assert ledger.path == act.path == ping_store.path == followup_queue._db_path() == cfg / "recharge.sqlite"

    attempt = ledger.reserve(target.key, "prompt", None)
    ledger.finish(attempt, "sent", "ok")
    act.record(target, "manual", "prompt", "accepted", "ok", "Continue")
    followup_queue.add_followup(target, kind="message", text="Next step")
    ping_store.save(pings.PingConfig(id="ping-1", provider="codex", mode="auto_weekly"))
    with closing(projects._database()) as db, db:
        db.execute("INSERT INTO workspaces VALUES ('ws-1','codex','Repo','/tmp/repo')")

    assert ledger.usage(target.key, "prompt").used == 1
    assert len(act.read()) == 1
    assert len(followup_queue.list_followups(target.key)) == 1
    assert ping_store.get("ping-1") is not None

    # Atomic multi-table rollback leaves no partial rows behind.
    with pytest.raises(RuntimeError, match="boom"):
        with unified_transaction() as db:
            db.execute("INSERT INTO tasks(key,phase,queued_at) VALUES ('rollback-task','queued',?)", (time.time(),))
            db.execute("INSERT INTO quota_observations(provider,profile,observed_at,resets_at,payload_json) VALUES ('codex','p',1.0,2,'{}')")
            raise RuntimeError("boom")

    assert queued_chats.snapshot("rollback-task") is None
    with closing(open_recharge_db()) as db:
        assert db.execute("SELECT COUNT(*) FROM quota_observations").fetchone()[0] == 0

    # No legacy standalone DB files were created.
    for legacy in ("delivery.sqlite", "followups.sqlite", "new-chats.sqlite", "pings.sqlite", "projects.sqlite"):
        assert not (cfg / legacy).exists()


def test_app_config_export_and_import_json_round_trip(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    export_path = tmp_path / "exports" / "config-backup.json"

    original = AppConfig(
        mode="desktop",
        provider="claude",
        grace_seconds=90,
        poll_seconds=45,
        log_privacy_level="minimal",
        continue_prompt="Custom resume",
    )
    original.export_json(export_path)
    assert export_path.is_file()
    assert _mode(export_path.parent) == 0o700
    assert _mode(export_path) == 0o600

    AppConfig(mode="cli", provider="codex", grace_seconds=10).save()
    restored = AppConfig.import_json(export_path, save=True)
    loaded = AppConfig.load()
    assert restored == loaded
    assert loaded.mode == "desktop"
    assert loaded.provider == "claude"
    assert loaded.grace_seconds == 90
    assert loaded.log_privacy_level == "minimal"
    assert loaded.continue_prompt == "Custom resume"
