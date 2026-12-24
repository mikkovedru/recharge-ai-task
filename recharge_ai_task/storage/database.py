"""Unified WAL-mode ``recharge.sqlite`` schema, legacy migration, and transactions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from ..config import config_dir
from ..fs_security import (
    ensure_private_sqlite,
    is_sqlite_initialized,
    mark_sqlite_initialized,
    read_sqlite_user_version,
)

_log = logging.getLogger("recharge-ai-task.storage")

SCHEMA_VERSION = 6
_UNIFIED_STORE_TAG = "recharge_unified"
_UNIFIED_SCHEMA_TAG = "recharge_unified_schema"
_MIGRATION_BASE_SCHEMA = "0001_unified_schema"
_MIGRATION_LEGACY_IMPORT = "0002_legacy_import"
_MIGRATION_IDEMPOTENCY = "0003_idempotency_keys"
_MIGRATION_RETRY_RECORDS = "0004_retry_records"
_MIGRATION_STORE_REVISIONS = "0005_store_revisions"
_MIGRATION_BUDGET_EVENTS = "0006_budget_events"
_MIGRATION_FOLLOWUP_DEPENDENCIES = "0007_followup_dependencies"

_SCOPED_WATCH_STATE_RE = re.compile(
    r"^watch-state-([a-z0-9_]+)-([a-z0-9_]+)-([0-9a-f]{16})\.json$",
    re.IGNORECASE,
)

_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "activity": (
        "id", "created", "title", "source", "action", "status",
        "detail", "message", "project_name", "provider",
    ),
    "attempts": (
        "id", "target", "action", "state", "detail",
        "created", "owner_pid", "owner_created_at", "idempotency_key",
    ),
    "custom_once": (
        "target", "token", "attempt", "state", "owner_pid", "owner_created_at",
    ),
    "followups": (
        "id", "target_key", "provider", "kind", "trigger", "text",
        "delivery_mode", "position", "status", "native_id", "detail",
        "created_at", "updated_at", "dispatched_at", "owner_pid", "owner_created_at",
        "idempotency_key",
    ),
    "tasks": (
        "key", "phase", "actual", "completed", "detail",
        "owner", "owner_created_at", "queued_at", "idempotency_key",
    ),
    "pings": (
        "id", "provider", "label", "mode", "enabled", "color",
        "schedule_kind", "time_of_day", "weekdays", "once_at",
        "active_hours_enabled", "active_start", "active_end",
        "delay_seconds", "skip_if_active", "message", "model",
        "effort", "profile", "quota_group", "created_at", "updated_at",
        "last_ping_at", "last_status", "last_detail", "next_run_at",
        "ping_count", "consecutive_errors",
    ),
    "workspaces": ("id", "provider", "name", "cwd"),
    "aliases": ("profile", "legacy", "native"),
}

LEGACY_DB_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("delivery.sqlite", ("activity", "attempts", "custom_once")),
    ("followups.sqlite", ("followups",)),
    ("new-chats.sqlite", ("tasks",)),
    ("pings.sqlite", ("pings",)),
    ("projects.sqlite", ("workspaces", "aliases")),
)

_SCHEMA_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS schema_migrations (
        name TEXT PRIMARY KEY,
        applied_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS activity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created REAL NOT NULL,
        title TEXT NOT NULL,
        source TEXT NOT NULL,
        action TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT NOT NULL,
        message TEXT NOT NULL,
        project_name TEXT NOT NULL DEFAULT '',
        provider TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS attempts (
        id INTEGER PRIMARY KEY,
        target TEXT NOT NULL,
        action TEXT NOT NULL,
        state TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL,
        owner_pid INTEGER,
        owner_created_at REAL,
        idempotency_key TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS attempts_target ON attempts(target, action, state)",
    """CREATE TABLE IF NOT EXISTS custom_once (
        target TEXT NOT NULL,
        token TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        state TEXT NOT NULL,
        owner_pid INTEGER,
        owner_created_at REAL,
        PRIMARY KEY(target, token)
    )""",
    """CREATE TABLE IF NOT EXISTS followups (
        id TEXT PRIMARY KEY,
        target_key TEXT NOT NULL,
        provider TEXT NOT NULL,
        kind TEXT NOT NULL,
        trigger TEXT NOT NULL,
        text TEXT NOT NULL,
        delivery_mode TEXT NOT NULL,
        position INTEGER NOT NULL,
        status TEXT NOT NULL,
        native_id TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        dispatched_at REAL,
        owner_pid INTEGER,
        owner_created_at REAL,
        idempotency_key TEXT,
        conditions_json TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_followups_target_pos ON followups(target_key, position, created_at)",
    """CREATE TABLE IF NOT EXISTS tasks (
        key TEXT PRIMARY KEY,
        phase TEXT NOT NULL,
        actual TEXT,
        completed TEXT NOT NULL DEFAULT '[]',
        detail TEXT NOT NULL DEFAULT '',
        owner INTEGER,
        owner_created_at REAL,
        queued_at REAL,
        idempotency_key TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS pings (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        label TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        color TEXT NOT NULL DEFAULT '',
        schedule_kind TEXT NOT NULL DEFAULT 'weekly',
        time_of_day TEXT NOT NULL DEFAULT '08:00',
        weekdays TEXT NOT NULL DEFAULT '[0]',
        once_at TEXT NOT NULL DEFAULT '',
        active_hours_enabled INTEGER NOT NULL DEFAULT 0,
        active_start TEXT NOT NULL DEFAULT '07:00',
        active_end TEXT NOT NULL DEFAULT '23:00',
        delay_seconds INTEGER NOT NULL DEFAULT 15,
        skip_if_active INTEGER NOT NULL DEFAULT 1,
        message TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        effort TEXT NOT NULL DEFAULT '',
        profile TEXT NOT NULL DEFAULT '',
        quota_group TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_ping_at REAL,
        last_status TEXT NOT NULL DEFAULT '',
        last_detail TEXT NOT NULL DEFAULT '',
        next_run_at REAL,
        ping_count INTEGER NOT NULL DEFAULT 0,
        consecutive_errors INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pings_provider ON pings(provider, created_at)",
    """CREATE TABLE IF NOT EXISTS workspaces (
        id TEXT PRIMARY KEY,
        provider TEXT,
        name TEXT,
        cwd TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS aliases (
        profile TEXT,
        legacy TEXT,
        native TEXT,
        PRIMARY KEY(profile, legacy)
    )""",
    """CREATE TABLE IF NOT EXISTS watch_state (
        mode TEXT NOT NULL,
        provider TEXT NOT NULL,
        profile TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(mode, provider, profile)
    )""",
    """CREATE TABLE IF NOT EXISTS quota_observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL,
        profile TEXT NOT NULL,
        observed_at REAL NOT NULL,
        resets_at INTEGER,
        payload_json TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_quota_obs_provider_time ON quota_observations(provider, profile, observed_at)",
    """CREATE TABLE IF NOT EXISTS idempotency_keys (
        idempotency_key TEXT PRIMARY KEY,
        scope_key TEXT NOT NULL,
        provider TEXT NOT NULL,
        profile TEXT NOT NULL,
        session_key TEXT NOT NULL,
        recovery_cycle TEXT NOT NULL,
        action TEXT NOT NULL,
        state TEXT NOT NULL,
        owner_pid INTEGER,
        owner_created_at REAL,
        native_request_id TEXT NOT NULL DEFAULT '',
        one_use_token TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_idempotency_scope_state ON idempotency_keys(scope_key, state)",
    "CREATE INDEX IF NOT EXISTS idx_idempotency_session_state ON idempotency_keys(session_key, state)",
    """CREATE TABLE IF NOT EXISTS retry_records (
        target_key TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        profile TEXT NOT NULL DEFAULT '',
        failure_id TEXT NOT NULL,
        failure_category TEXT NOT NULL,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL DEFAULT 0.0,
        provider_retry_hint REAL,
        last_outcome TEXT NOT NULL DEFAULT '',
        eligible INTEGER NOT NULL DEFAULT 1,
        detail TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_retry_records_provider ON retry_records(provider, eligible, next_attempt_at)",
    """CREATE TABLE IF NOT EXISTS store_revisions (
        domain TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS budget_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at REAL NOT NULL,
        provider TEXT NOT NULL DEFAULT '',
        profile TEXT NOT NULL DEFAULT '',
        project_name TEXT NOT NULL DEFAULT '',
        target_key TEXT NOT NULL,
        action TEXT NOT NULL DEFAULT 'prompt',
        reset_cycle TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_budget_events_time ON budget_events(created_at, provider, project_name)",
    "CREATE INDEX IF NOT EXISTS idx_budget_events_cycle ON budget_events(reset_cycle, created_at)",
)

_REQUIRED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("activity", "provider", "TEXT NOT NULL DEFAULT ''"),
    ("activity", "project_name", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "owner_pid", "INTEGER"),
    ("attempts", "owner_created_at", "REAL"),
    ("attempts", "idempotency_key", "TEXT"),
    ("custom_once", "owner_created_at", "REAL"),
    ("followups", "owner_created_at", "REAL"),
    ("followups", "idempotency_key", "TEXT"),
    ("followups", "conditions_json", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "owner_created_at", "REAL"),
    ("tasks", "queued_at", "REAL"),
    ("tasks", "idempotency_key", "TEXT"),
)

_REQUIRED_TABLES = frozenset({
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
    "idempotency_keys",
    "retry_records",
    "store_revisions",
    "budget_events",
})


def recharge_db_path(root: Path | None = None) -> Path:
    """Return the unified SQLite database path under ``root`` (or ``config_dir()``)."""
    base = Path(root) if root is not None else config_dir()
    return base / "recharge.sqlite"


def _configure_connection(conn: sqlite3.Connection, timeout: float) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    busy_ms = max(100, int(float(timeout) * 1000))
    conn.execute(f"PRAGMA busy_timeout={busy_ms}")


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _schema_ready(conn: sqlite3.Connection) -> bool:
    if not _REQUIRED_TABLES.issubset(_existing_tables(conn)):
        return False
    checked: dict[str, set[str]] = {}
    for table, col, _ddl in _REQUIRED_COLUMNS:
        cols = checked.get(table)
        if cols is None:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            checked[table] = cols
        if col not in cols:
            return False
    return True


def _apply_schema(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA_DDL:
        conn.execute(stmt)
    existing_cols: dict[str, set[str]] = {}
    for table, col, col_ddl in _REQUIRED_COLUMNS:
        cols = existing_cols.get(table)
        if cols is None:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            existing_cols[table] = cols
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_ddl}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(name, applied_at) VALUES (?, ?)",
        (_MIGRATION_BASE_SCHEMA, time.time()),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(name, applied_at) VALUES (?, ?)",
        (_MIGRATION_IDEMPOTENCY, time.time()),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(name, applied_at) VALUES (?, ?)",
        (_MIGRATION_RETRY_RECORDS, time.time()),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(name, applied_at) VALUES (?, ?)",
        (_MIGRATION_STORE_REVISIONS, time.time()),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(name, applied_at) VALUES (?, ?)",
        (_MIGRATION_BUDGET_EVENTS, time.time()),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(name, applied_at) VALUES (?, ?)",
        (_MIGRATION_FOLLOWUP_DEPENDENCIES, time.time()),
    )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _has_migration(conn: sqlite3.Connection, name: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=?",
            (name,),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _is_regular_non_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _copy_legacy_table(
    target: sqlite3.Connection,
    source: sqlite3.Connection,
    table: str,
) -> int:
    allowed = _TABLE_COLUMNS[table]
    src_tables = _existing_tables(source)
    if table not in src_tables:
        return 0
    src_cols = [row[1] for row in source.execute(f"PRAGMA table_info({table})").fetchall()]
    common = [col for col in allowed if col in src_cols]
    if not common:
        return 0
    col_list = ", ".join(common)
    placeholders = ", ".join("?" for _ in common)
    rows = source.execute(f"SELECT {col_list} FROM {table}").fetchall()
    if not rows:
        return 0
    target.executemany(
        f"INSERT OR IGNORE INTO {table} ({col_list}) VALUES ({placeholders})",
        rows,
    )
    return len(rows)


def _migrate_legacy_files(conn: sqlite3.Connection, root: Path, db_path: Path) -> None:
    """Import rows from legacy SQLite files and ``watch-state-*.json`` without removing them."""
    db_resolved = db_path.resolve(strict=False)
    for filename, tables in LEGACY_DB_TABLES:
        legacy_path = root / filename
        if not _is_regular_non_symlink(legacy_path):
            continue
        if legacy_path.resolve(strict=False) == db_resolved:
            continue
        try:
            with closing(sqlite3.connect(legacy_path, timeout=2.0)) as source:
                for table in tables:
                    _copy_legacy_table(conn, source, table)
        except sqlite3.Error:
            _log.exception("Failed migrating legacy database %s", legacy_path.name)

    try:
        entries = sorted(root.glob("watch-state-*.json"))
    except OSError:
        entries = []
    for entry in entries:
        if not _is_regular_non_symlink(entry):
            continue
        try:
            raw_text = entry.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                continue
            updated_at = float(os.lstat(entry).st_mtime)
        except (OSError, ValueError, TypeError):
            _log.warning("Skipping unreadable legacy watch-state file %s", entry.name)
            continue
        match = _SCOPED_WATCH_STATE_RE.match(entry.name)
        if match:
            mode, provider, digest = match.group(1).lower(), match.group(2).lower(), match.group(3).lower()
            profile = f"legacy:{digest}"
        else:
            mode, provider, profile = "desktop", "legacy", f"file:{entry.name}"
        conn.execute(
            "INSERT OR IGNORE INTO watch_state(mode, provider, profile, payload_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (mode, provider, profile, json.dumps(parsed), updated_at),
        )


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) == 5
    return "locked" in str(exc).lower()


def is_unified_db_initialized(path: Path | None = None, *, migrate_legacy: bool = True) -> bool:
    """Return True if the unified DB at ``path`` is cached as initialized."""
    db_path = Path(path) if path is not None else recharge_db_path()
    should_migrate = migrate_legacy and db_path.name == "recharge.sqlite"
    cache_tag = _UNIFIED_STORE_TAG if should_migrate else _UNIFIED_SCHEMA_TAG
    return is_sqlite_initialized(cache_tag, db_path)


def has_store_or_legacy_file(path: Path | None = None, *, legacy_names: tuple[str, ...] = ()) -> bool:
    """Return True if ``path`` exists or any named legacy file exists beside it."""
    db_path = Path(path) if path is not None else recharge_db_path()
    if db_path.exists():
        return True
    if db_path.name != "recharge.sqlite":
        return False
    parent = db_path.parent
    return any((parent / name).is_file() for name in legacy_names)


def open_recharge_db(
    path: Path | None = None,
    *,
    timeout: float = 5.0,
    migrate_legacy: bool = True,
    verify_schema: bool = False,
) -> sqlite3.Connection:
    """Open ``recharge.sqlite`` in WAL mode with schema init, caching, and legacy migration."""
    db_path = Path(path) if path is not None else recharge_db_path()
    should_migrate = migrate_legacy and db_path.name == "recharge.sqlite"
    cache_tag = _UNIFIED_STORE_TAG if should_migrate else _UNIFIED_SCHEMA_TAG

    if is_sqlite_initialized(cache_tag, db_path):
        conn = sqlite3.connect(db_path, timeout=timeout)
        _configure_connection(conn, timeout)
        return conn

    ensure_private_sqlite(db_path)
    header_version = read_sqlite_user_version(db_path)
    check_existing = header_version is not None and header_version >= SCHEMA_VERSION

    deadline = time.monotonic() + max(1.0, float(timeout))
    while True:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(db_path, timeout=min(timeout, max(0.2, deadline - time.monotonic())))
            _configure_connection(conn, timeout)

            schema_ok = check_existing and (not verify_schema or _schema_ready(conn))
            if not schema_ok:
                journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                if str(journal_mode).lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if not _schema_ready(conn):
                        _apply_schema(conn)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

            if should_migrate and not _has_migration(conn, _MIGRATION_LEGACY_IMPORT):
                journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                if str(journal_mode).lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if not _has_migration(conn, _MIGRATION_LEGACY_IMPORT):
                        _migrate_legacy_files(conn, db_path.parent, db_path)
                        conn.execute(
                            "INSERT OR IGNORE INTO schema_migrations(name, applied_at) VALUES (?, ?)",
                            (_MIGRATION_LEGACY_IMPORT, time.time()),
                        )
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

            ensure_private_sqlite(db_path)
            mark_sqlite_initialized(_UNIFIED_SCHEMA_TAG, db_path)
            if should_migrate:
                mark_sqlite_initialized(_UNIFIED_STORE_TAG, db_path)
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                conn.close()
            remaining = deadline - time.monotonic()
            if not _is_busy_error(exc) or remaining <= 0:
                raise
            time.sleep(min(0.02, remaining))
        except BaseException:
            if conn is not None:
                conn.close()
            raise


@contextmanager
def unified_transaction(
    path: Path | None = None,
    *,
    timeout: float = 5.0,
) -> Iterator[sqlite3.Connection]:
    """Run atomic multi-table writes inside a single ``BEGIN IMMEDIATE`` transaction."""
    conn = open_recharge_db(path, timeout=timeout)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
