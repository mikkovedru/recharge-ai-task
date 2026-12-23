"""Regression tests for SQLite schema versioning and initialized-DB caching."""

from __future__ import annotations

from contextlib import closing
import os
import sqlite3
import stat

import pytest

from recharge_ai_task import delivery_policy, followup_queue, fs_security, pings, queued_chats


_FORBIDDEN_INIT_TOKENS = (
    "BEGIN IMMEDIATE",
    "CREATE TABLE",
    "CREATE INDEX",
    "ALTER TABLE",
    "PRAGMA table_info",
    "PRAGMA journal_mode=WAL",
)


def _trace_connect(monkeypatch, module, statements: list[str], connections: list[sqlite3.Connection] | None = None):
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        if connections is not None:
            connections.append(conn)
        return conn

    monkeypatch.setattr(module.sqlite3, "connect", traced)


def _assert_no_init_ddl(statements: list[str]) -> None:
    for stmt in statements:
        upper = stmt.upper()
        for token in _FORBIDDEN_INIT_TOKENS:
            assert token.upper() not in upper, f"Unexpected init statement on initialized DB: {stmt!r}"


def _clear_init_cache() -> None:
    with fs_security._INIT_CACHE_LOCK:
        fs_security._INITIALIZED_SQLITE.clear()


def _user_version(path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def test_ledger_fast_path_skips_ddl_and_reads_under_write_lock(monkeypatch, tmp_path):
    db_path = tmp_path / "delivery.sqlite"
    delivery_policy.UsageLedger(db_path)
    assert _user_version(db_path) == delivery_policy._SCHEMA_VERSION

    real_connect = sqlite3.connect
    statements: list[str] = []
    connections: list[sqlite3.Connection] = []
    _trace_connect(monkeypatch, delivery_policy, statements, connections)

    with closing(real_connect(db_path, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            ledger = delivery_policy.UsageLedger(db_path)
            assert connections == []
            assert statements == []
            assert ledger.usage("t1", "prompt") == delivery_policy.Usage(0, 0)
            assert ledger.snapshot() == {}
            assert ledger.once_state("t1", "tok") is None
        finally:
            writer.execute("ROLLBACK")

    _assert_no_init_ddl(statements)
    assert not any("PRAGMA USER_VERSION" in s.upper() for s in statements)


def test_followups_fast_path_skips_ddl_and_reads_under_write_lock(monkeypatch, tmp_path):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    db_path = followup_queue._db_path()
    assert followup_queue.list_followups() == []
    with closing(followup_queue._db()):
        pass
    assert _user_version(db_path) == followup_queue._SCHEMA_VERSION

    real_connect = sqlite3.connect
    statements: list[str] = []
    _trace_connect(monkeypatch, followup_queue, statements)

    with closing(real_connect(db_path, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert followup_queue.list_followups() == []
        finally:
            writer.execute("ROLLBACK")

    _assert_no_init_ddl(statements)
    assert not any("PRAGMA USER_VERSION" in s.upper() for s in statements)


def test_pings_fast_path_skips_wal_pragma_and_ddl_under_write_lock(monkeypatch, tmp_path):
    db_path = tmp_path / "pings.sqlite"
    store = pings.PingStore(db_path)
    with closing(store._connect()):
        pass
    assert _user_version(db_path) == pings._SCHEMA_VERSION

    real_connect = sqlite3.connect
    statements: list[str] = []
    _trace_connect(monkeypatch, pings, statements)

    with closing(real_connect(db_path, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert store.list_pings() == []
        finally:
            writer.execute("ROLLBACK")

    _assert_no_init_ddl(statements)
    assert not any("PRAGMA USER_VERSION" in s.upper() for s in statements)
    assert not any("PRAGMA JOURNAL_MODE" in s.upper() for s in statements)


def test_queued_chats_fast_path_skips_ddl_and_reads_under_write_lock(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg_dir))
    db_path = cfg_dir / "new-chats.sqlite"
    assert queued_chats.snapshot("missing") is None
    assert _user_version(db_path) == queued_chats._SCHEMA_VERSION

    real_connect = sqlite3.connect
    statements: list[str] = []
    _trace_connect(monkeypatch, queued_chats, statements)

    with closing(real_connect(db_path, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert queued_chats.snapshot("missing") is None
        finally:
            writer.execute("ROLLBACK")

    _assert_no_init_ddl(statements)
    assert not any("PRAGMA USER_VERSION" in s.upper() for s in statements)


def test_cold_cache_on_initialized_dbs_skips_ddl_and_write_locks(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg_dir))
    delivery_db = cfg_dir / "delivery.sqlite"
    followups_db = cfg_dir / "followups.sqlite"
    pings_db = cfg_dir / "pings.sqlite"
    chats_db = cfg_dir / "new-chats.sqlite"

    delivery_policy.UsageLedger(delivery_db)
    with closing(followup_queue._db()):
        pass
    with closing(pings.PingStore(pings_db)._connect()):
        pass
    assert queued_chats.snapshot("missing") is None

    _clear_init_cache()
    real_connect = sqlite3.connect

    def traced_for(target_statements: list[str]):
        def _traced(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(target_statements.append)
            return conn
        return _traced

    ledger_stmts: list[str] = []
    monkeypatch.setattr(delivery_policy.sqlite3, "connect", traced_for(ledger_stmts))
    with closing(real_connect(delivery_db, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            delivery_policy.UsageLedger(delivery_db)
        finally:
            writer.execute("ROLLBACK")
    for stmt in ledger_stmts:
        upper = stmt.upper()
        for token in ("BEGIN IMMEDIATE", "CREATE TABLE", "CREATE INDEX", "ALTER TABLE"):
            assert token not in upper, f"Unexpected write/DDL statement on cold ledger init: {stmt!r}"

    followup_stmts: list[str] = []
    monkeypatch.setattr(followup_queue.sqlite3, "connect", traced_for(followup_stmts))
    with closing(real_connect(followups_db, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert followup_queue.list_followups() == []
        finally:
            writer.execute("ROLLBACK")
    _assert_no_init_ddl(followup_stmts)

    ping_stmts: list[str] = []
    monkeypatch.setattr(pings.sqlite3, "connect", traced_for(ping_stmts))
    with closing(real_connect(pings_db, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert pings.PingStore(pings_db).list_pings() == []
        finally:
            writer.execute("ROLLBACK")
    _assert_no_init_ddl(ping_stmts)

    chat_stmts: list[str] = []
    monkeypatch.setattr(queued_chats.sqlite3, "connect", traced_for(chat_stmts))
    with closing(real_connect(chats_db, timeout=0.2, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert queued_chats.snapshot("missing") is None
        finally:
            writer.execute("ROLLBACK")
    _assert_no_init_ddl(chat_stmts)


def test_ledger_cold_start_repairs_in_place_mutated_schema_even_with_current_user_version(tmp_path):
    db_path = tmp_path / "delivery.sqlite"
    delivery_policy.UsageLedger(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE attempts")
        conn.execute(
            "CREATE TABLE attempts (id INTEGER PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL, "
            "state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL)"
        )
        conn.commit()
    assert _user_version(db_path) == delivery_policy._SCHEMA_VERSION

    _clear_init_cache()
    ledger = delivery_policy.UsageLedger(db_path)
    attempt = ledger.reserve("t1", "prompt", 1)
    assert attempt >= 1
    with closing(sqlite3.connect(db_path)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(attempts)")}
        assert {"owner_pid", "owner_created_at"}.issubset(cols)


def _replace_with_fresh_sqlite_inode(path) -> None:
    replacement = path.with_suffix(".replacement")
    old_ino = path.stat().st_ino
    with closing(sqlite3.connect(replacement)) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        conn.commit()
    assert replacement.stat().st_ino != old_ino
    os.replace(replacement, path)


def test_replaced_inode_invalidates_cache_and_reinitializes(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg_dir))
    delivery_db = cfg_dir / "delivery.sqlite"
    followups_db = cfg_dir / "followups.sqlite"
    pings_db = cfg_dir / "pings.sqlite"
    chats_db = cfg_dir / "new-chats.sqlite"

    delivery_policy.UsageLedger(delivery_db)
    with closing(followup_queue._db()):
        pass
    with closing(pings.PingStore(pings_db)._connect()):
        pass
    assert queued_chats.snapshot("missing") is None

    for path in (delivery_db, followups_db, pings_db, chats_db):
        _replace_with_fresh_sqlite_inode(path)

    ledger = delivery_policy.UsageLedger(delivery_db)
    assert ledger.usage("t1", "prompt") == delivery_policy.Usage(0, 0)
    assert _user_version(delivery_db) == delivery_policy._SCHEMA_VERSION

    assert followup_queue.list_followups() == []
    assert _user_version(followups_db) == followup_queue._SCHEMA_VERSION

    assert pings.PingStore(pings_db).list_pings() == []
    assert _user_version(pings_db) == pings._SCHEMA_VERSION
    with closing(sqlite3.connect(pings_db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    assert queued_chats.snapshot("missing") is None
    assert _user_version(chats_db) == queued_chats._SCHEMA_VERSION


def test_legacy_user_version_zero_migrates_and_sets_version(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg_dir))

    delivery_db = cfg_dir / "delivery.sqlite"
    with closing(sqlite3.connect(delivery_db)) as conn:
        conn.execute(
            "CREATE TABLE attempts (id INTEGER PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL, "
            "state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL)"
        )
        conn.commit()
    assert _user_version(delivery_db) == 0
    delivery_policy.UsageLedger(delivery_db)
    assert _user_version(delivery_db) == delivery_policy._SCHEMA_VERSION
    with closing(sqlite3.connect(delivery_db)) as conn:
        assert "owner_created_at" in {r[1] for r in conn.execute("PRAGMA table_info(attempts)")}
        assert "owner_created_at" in {r[1] for r in conn.execute("PRAGMA table_info(custom_once)")}

    followups_db = cfg_dir / "followups.sqlite"
    with closing(sqlite3.connect(followups_db)) as conn:
        conn.execute("""CREATE TABLE followups (
            id TEXT PRIMARY KEY, target_key TEXT NOT NULL, provider TEXT NOT NULL,
            kind TEXT NOT NULL, trigger TEXT NOT NULL, text TEXT NOT NULL,
            delivery_mode TEXT NOT NULL, position INTEGER NOT NULL, status TEXT NOT NULL,
            native_id TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL, dispatched_at REAL,
            owner_pid INTEGER
        )""")
        conn.commit()
    assert _user_version(followups_db) == 0
    assert followup_queue.list_followups() == []
    assert _user_version(followups_db) == followup_queue._SCHEMA_VERSION
    with closing(sqlite3.connect(followups_db)) as conn:
        assert "owner_created_at" in {r[1] for r in conn.execute("PRAGMA table_info(followups)")}

    pings_db = cfg_dir / "pings.sqlite"
    with closing(sqlite3.connect(pings_db)) as conn:
        conn.execute(pings._SCHEMA)
        conn.commit()
    assert _user_version(pings_db) == 0
    assert pings.PingStore(pings_db).list_pings() == []
    assert _user_version(pings_db) == pings._SCHEMA_VERSION
    with closing(sqlite3.connect(pings_db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    chats_db = cfg_dir / "new-chats.sqlite"
    with closing(sqlite3.connect(chats_db)) as conn:
        conn.execute(
            "CREATE TABLE tasks (key TEXT PRIMARY KEY, phase TEXT NOT NULL, actual TEXT, "
            "completed TEXT NOT NULL DEFAULT '[]', detail TEXT NOT NULL DEFAULT '', owner INTEGER)"
        )
        conn.commit()
    assert _user_version(chats_db) == 0
    assert queued_chats.snapshot("missing") is None
    assert _user_version(chats_db) == queued_chats._SCHEMA_VERSION
    with closing(sqlite3.connect(chats_db)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert {"owner_created_at", "queued_at"}.issubset(cols)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission bits")
def test_loosened_mode_bypasses_cache_and_retightens(tmp_path):
    db_path = tmp_path / "delivery.sqlite"
    delivery_policy.UsageLedger(db_path)
    os.chmod(db_path, 0o644)
    assert stat.S_IMODE(os.lstat(db_path).st_mode) == 0o644

    assert not fs_security.is_sqlite_initialized(delivery_policy._LEDGER_STORE_TAG, db_path)
    delivery_policy.UsageLedger(db_path)
    assert stat.S_IMODE(os.lstat(db_path).st_mode) == 0o600
    assert fs_security.is_sqlite_initialized(delivery_policy._LEDGER_STORE_TAG, db_path)


def test_non_file_sqlite_targets_are_never_cached(tmp_path):
    assert fs_security._sqlite_init_key("tag", tmp_path / "missing.sqlite") is None
    assert fs_security._sqlite_init_key("tag", ":memory:") is None
    assert fs_security._sqlite_init_key("tag", "file::memory:?cache=shared") is None
