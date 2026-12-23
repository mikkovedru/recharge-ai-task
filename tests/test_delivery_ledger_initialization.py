import sqlite3

import pytest

from recharge_ai_task import delivery_policy
from recharge_ai_task.delivery_policy import UsageLedger, Usage


def legacy_database(path):
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL)")
        database.execute("INSERT INTO attempts VALUES (7, 'target', 'prompt', 'sent', 'preserved', 0)")


@pytest.mark.parametrize("statement", ("CREATE TABLE IF NOT EXISTS attempts", "ALTER TABLE attempts", "CREATE INDEX", "CREATE TABLE IF NOT EXISTS custom_once"))
def test_busy_initialization_rolls_back_closes_and_reopens(monkeypatch, tmp_path, statement):
    path = tmp_path / "delivery.sqlite"
    legacy_database(path)
    connect = sqlite3.connect
    connections = []
    before_retry = []

    class BusyConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if len(connections) == 1 and sql.startswith(statement):
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args, **kwargs)

    def open_database(*args, **kwargs):
        if connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connections[-1].execute("SELECT 1")
            with connect(path) as database:
                before_retry.append({row[1] for row in database.execute("PRAGMA table_info(attempts)")})
        database = connect(*args, **kwargs, factory=BusyConnection)
        connections.append(database)
        return database

    monkeypatch.setattr(delivery_policy.sqlite3, "connect", open_database)
    ledger = UsageLedger(path)
    assert len(connections) == 2
    assert all("owner_pid" not in columns for columns in before_retry)
    monkeypatch.setattr(delivery_policy.sqlite3, "connect", connect)
    assert ledger.usage("target", "prompt") == Usage(1, 0)
    with ledger.connection() as database:
        assert database.execute("SELECT id, detail, owner_pid FROM attempts").fetchall() == [(7, "preserved", None)]
        assert database.execute("SELECT COUNT(*) FROM custom_once").fetchone() == (0,)


@pytest.mark.parametrize("code,message", ((6, "database is locked"), (8, "attempt to write a readonly database"), (None, "disk I/O error")))
def test_non_busy_initialization_error_is_not_retried(monkeypatch, tmp_path, code, message):
    error = sqlite3.OperationalError(message)
    if code is not None:
        error.sqlite_errorcode = code
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(args)
        raise error

    monkeypatch.setattr(delivery_policy.sqlite3, "connect", unavailable)
    monkeypatch.setattr(delivery_policy.time, "sleep", lambda _: pytest.fail("Non-busy failure was retried"))
    with pytest.raises(sqlite3.OperationalError) as raised:
        UsageLedger(tmp_path / "delivery.sqlite")
    assert raised.value is error
    assert len(calls) == 1


@pytest.mark.parametrize("code", (None, 5, 261))
def test_persistent_busy_initialization_has_a_deadline(monkeypatch, tmp_path, code):
    elapsed = [0.0]
    timeouts = []
    error = sqlite3.OperationalError("database is locked")
    if code is not None:
        error.sqlite_errorcode = code

    def locked(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        elapsed[0] += .5
        raise error

    monkeypatch.setattr(delivery_policy.sqlite3, "connect", locked)
    monkeypatch.setattr(delivery_policy.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(delivery_policy.time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    with pytest.raises(sqlite3.OperationalError) as raised:
        UsageLedger(tmp_path / "delivery.sqlite")
    assert raised.value is error
    assert len(timeouts) > 1
    assert 5 <= elapsed[0] < 6
    assert all(0 <= timeout <= 2 for timeout in timeouts)
    assert timeouts[-1] < timeouts[0]


def test_migration_locks_before_schema_inspection(monkeypatch, tmp_path):
    path = tmp_path / "delivery.sqlite"
    legacy_database(path)
    connect = sqlite3.connect
    statements = []

    def traced(*args, **kwargs):
        database = connect(*args, **kwargs)
        database.set_trace_callback(statements.append)
        return database

    monkeypatch.setattr(delivery_policy.sqlite3, "connect", traced)
    UsageLedger(path)
    assert statements[0] == "BEGIN IMMEDIATE"
    assert statements[-1] == "COMMIT"
    assert any("ALTER TABLE attempts ADD COLUMN owner_pid" in statement for statement in statements)


def test_legacy_schema_without_owner_created_at_migrates_and_uses_pid_fallback(tmp_path):
    import os

    path = tmp_path / "delivery.sqlite"
    pid = os.getpid()
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE attempts (id INTEGER PRIMARY KEY, target TEXT NOT NULL, action TEXT NOT NULL, "
            "state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL, owner_pid INTEGER)"
        )
        database.execute(
            "CREATE TABLE custom_once (target TEXT NOT NULL, token TEXT NOT NULL, attempt INTEGER NOT NULL, "
            "state TEXT NOT NULL, owner_pid INTEGER, PRIMARY KEY(target,token))"
        )
        database.execute("INSERT INTO attempts VALUES (1, 'target', 'prompt', 'pending', '', 0, ?)", (pid,))
        database.execute("INSERT INTO custom_once VALUES ('target', 'tok', 1, 'pending', ?)", (pid,))

    ledger = UsageLedger(path)
    with ledger.connection() as database:
        assert "owner_created_at" in {row[1] for row in database.execute("PRAGMA table_info(attempts)")}
        assert "owner_created_at" in {row[1] for row in database.execute("PRAGMA table_info(custom_once)")}
        assert database.execute("SELECT owner_pid, owner_created_at FROM attempts WHERE id=1").fetchone() == (pid, None)
        assert database.execute("SELECT owner_pid, owner_created_at FROM custom_once").fetchone() == (pid, None)

    assert ledger.once_state("target", "tok") == "pending"
    with pytest.raises(ValueError, match="in progress"):
        ledger.reset(["target"])
