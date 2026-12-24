"""Monotonic revision counters across Recharge state stores for low-overhead polling."""

from __future__ import annotations

import atexit
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from urllib.parse import quote

from .database import unified_transaction

_log = logging.getLogger("recharge-ai-task.storage.revisions")

REVISION_DOMAINS: tuple[str, ...] = (
    "config",
    "inventory",
    "queue",
    "allowance",
    "activity",
)
_VALID_DOMAINS = frozenset(REVISION_DOMAINS)
_READER_CACHE_MAX = 16


@dataclass(frozen=True)
class RevisionSnapshot:
    """Immutable snapshot of monotonic revisions for all state domains."""

    config: int = 0
    inventory: int = 0
    queue: int = 0
    allowance: int = 0
    activity: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "config": self.config,
            "inventory": self.inventory,
            "queue": self.queue,
            "allowance": self.allowance,
            "activity": self.activity,
        }

    @property
    def token(self) -> tuple[int, ...]:
        return (self.config, self.inventory, self.queue, self.allowance, self.activity)

    def changed_domains(self, other: RevisionSnapshot) -> tuple[str, ...]:
        return tuple(
            domain
            for domain in REVISION_DOMAINS
            if getattr(self, domain) != getattr(other, domain)
        )


class _ReaderEntry:
    __slots__ = ("file_key", "conn", "data_version", "snapshot")

    def __init__(
        self,
        file_key: tuple[int, int],
        conn: sqlite3.Connection,
        data_version: int,
        snapshot: RevisionSnapshot,
    ) -> None:
        self.file_key = file_key
        self.conn = conn
        self.data_version = data_version
        self.snapshot = snapshot


_STATE_LOCK = threading.Lock()
_READER_CACHE: OrderedDict[str, _ReaderEntry] = OrderedDict()
_FALLBACK_REVS: dict[str, dict[str, int]] = {}
_FALLBACK_FILE_KEYS: dict[str, tuple[int, int] | None] = {}


def _validate_domain(domain: str) -> str:
    if domain not in _VALID_DOMAINS:
        raise ValueError(
            f"Unknown revision domain {domain!r} (expected one of {', '.join(REVISION_DOMAINS)})"
        )
    return domain


def _resolve_config_root(root: Path | None) -> Path:
    if root is not None:
        return Path(root)
    from .._migration import environment_value

    explicit = environment_value("CONFIG_DIR")
    return Path(explicit).expanduser() if explicit else Path.home() / ".recharge-ai-task"


def _db_path(root: Path | None = None) -> Path:
    return _resolve_config_root(root) / "recharge.sqlite"


def _db_key(path: Path) -> str:
    return str(path.resolve(strict=False))


def _stat_regular_file(path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_dev, st.st_ino)


def _close_conn_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except sqlite3.Error:
        pass


def clear_revision_cache() -> None:
    """Close cached read connections and clear in-process fallback revision state."""
    with _STATE_LOCK:
        for entry in _READER_CACHE.values():
            _close_conn_quietly(entry.conn)
        _READER_CACHE.clear()
        _FALLBACK_REVS.clear()
        _FALLBACK_FILE_KEYS.clear()


atexit.register(clear_revision_cache)


def _rows_to_snapshot(rows: list[tuple[object, object]]) -> RevisionSnapshot:
    values = {domain: 0 for domain in REVISION_DOMAINS}
    for domain, revision in rows:
        if domain in _VALID_DOMAINS:
            try:
                values[str(domain)] = max(0, int(revision))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
    return RevisionSnapshot(**values)


def _query_revisions_ro(conn: sqlite3.Connection) -> RevisionSnapshot:
    try:
        rows = conn.execute("SELECT domain, revision FROM store_revisions").fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return RevisionSnapshot()
        raise
    return _rows_to_snapshot(rows)


def _open_ro_conn(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(db_path), safe='/')}?mode=ro"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=2.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.execute("PRAGMA busy_timeout=1000")
    return conn


def _merge_fallback(db_key: str, snapshot: RevisionSnapshot) -> RevisionSnapshot:
    fallback = _FALLBACK_REVS.get(db_key)
    if not fallback:
        return snapshot
    return RevisionSnapshot(
        config=max(snapshot.config, fallback.get("config", 0)),
        inventory=max(snapshot.inventory, fallback.get("inventory", 0)),
        queue=max(snapshot.queue, fallback.get("queue", 0)),
        allowance=max(snapshot.allowance, fallback.get("allowance", 0)),
        activity=max(snapshot.activity, fallback.get("activity", 0)),
    )


def _bump_fallback(db_key: str, domain: str, *, floor: int = 0) -> int:
    with _STATE_LOCK:
        bucket = _FALLBACK_REVS.setdefault(db_key, {})
        next_rev = max(bucket.get(domain, 0), max(0, int(floor))) + 1
        bucket[domain] = next_rev
        return next_rev


def _get_fallback_floor(db_key: str, domain: str) -> int:
    with _STATE_LOCK:
        bucket = _FALLBACK_REVS.get(db_key)
        return bucket.get(domain, 0) if bucket else 0


def _clear_fallback_domain(db_key: str, domain: str, persisted_rev: int) -> None:
    with _STATE_LOCK:
        bucket = _FALLBACK_REVS.get(db_key)
        if bucket and bucket.get(domain, 0) <= persisted_rev:
            bucket.pop(domain, None)
            if not bucket:
                _FALLBACK_REVS.pop(db_key, None)
                _FALLBACK_FILE_KEYS.pop(db_key, None)


def _sync_fallback_file_key(db_key: str, file_key: tuple[int, int] | None) -> None:
    previous = _FALLBACK_FILE_KEYS.get(db_key)
    if previous is not None and file_key is not None and previous != file_key:
        _FALLBACK_REVS.pop(db_key, None)
    if file_key is not None:
        _FALLBACK_FILE_KEYS[db_key] = file_key


def _upsert_revision(conn: sqlite3.Connection, domain: str, *, floor: int = 0) -> int:
    now = time.time()
    initial = max(1, int(floor) + 1)
    conn.execute(
        "INSERT INTO store_revisions(domain, revision, updated_at) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(domain) DO UPDATE SET "
        "revision = MAX(store_revisions.revision, ?) + 1, "
        "updated_at = excluded.updated_at",
        (domain, initial, now, max(0, int(floor))),
    )
    row = conn.execute(
        "SELECT revision FROM store_revisions WHERE domain = ?",
        (domain,),
    ).fetchone()
    return int(row[0]) if row is not None else initial


def bump_revision(
    domain: str,
    *,
    conn: sqlite3.Connection | None = None,
    root: Path | None = None,
    persist_if_exists: bool = False,
) -> int:
    """Atomically increment and return the monotonic revision for ``domain``.

    When ``conn`` is provided, the increment runs inside the caller's open
    connection/transaction without opening another SQLite handle.
    """
    _validate_domain(domain)
    if conn is not None:
        return _upsert_revision(conn, domain)

    db_path = _db_path(root)
    db_key = _db_key(db_path)
    if persist_if_exists and _stat_regular_file(db_path) is None:
        return _bump_fallback(db_key, domain)

    floor = _get_fallback_floor(db_key, domain)
    try:
        with unified_transaction(db_path) as tx:
            rev = _upsert_revision(tx, domain, floor=floor)
    except (OSError, sqlite3.Error) as exc:
        _log.debug("Falling back to in-process revision bump for %s: %s", domain, exc)
        db_floor = 0
        file_key = _stat_regular_file(db_path)
        if file_key is not None:
            try:
                with closing(_open_ro_conn(db_path)) as ro_conn:
                    db_floor = getattr(_query_revisions_ro(ro_conn), domain)
            except (OSError, sqlite3.Error):
                pass
        return _bump_fallback(db_key, domain, floor=max(floor, db_floor))

    file_key = _stat_regular_file(db_path)
    with _STATE_LOCK:
        _sync_fallback_file_key(db_key, file_key)
    _clear_fallback_domain(db_key, domain, rev)
    return rev


def _read_db_snapshot_cached(db_path: Path, db_key: str, file_key: tuple[int, int]) -> RevisionSnapshot:
    if os.name == "nt":
        with closing(_open_ro_conn(db_path)) as conn:
            return _query_revisions_ro(conn)

    with _STATE_LOCK:
        _sync_fallback_file_key(db_key, file_key)
        entry = _READER_CACHE.get(db_key)
        if entry is not None and entry.file_key == file_key:
            try:
                dv = int(entry.conn.execute("PRAGMA data_version").fetchone()[0])
                if dv == entry.data_version:
                    _READER_CACHE.move_to_end(db_key)
                    return entry.snapshot
                # Read data_version before querying so a concurrent commit forces a refresh next time.
                snapshot = _query_revisions_ro(entry.conn)
                entry.data_version = dv
                entry.snapshot = snapshot
                _READER_CACHE.move_to_end(db_key)
                return snapshot
            except sqlite3.Error:
                _close_conn_quietly(entry.conn)
                _READER_CACHE.pop(db_key, None)
        elif entry is not None:
            _close_conn_quietly(entry.conn)
            _READER_CACHE.pop(db_key, None)

        conn = _open_ro_conn(db_path)
        try:
            dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
            snapshot = _query_revisions_ro(conn)
        except BaseException:
            _close_conn_quietly(conn)
            raise
        _READER_CACHE[db_key] = _ReaderEntry(file_key, conn, dv, snapshot)
        _READER_CACHE.move_to_end(db_key)
        while len(_READER_CACHE) > _READER_CACHE_MAX:
            _old_key, old_entry = _READER_CACHE.popitem(last=False)
            _close_conn_quietly(old_entry.conn)
        return snapshot


def current_revisions(root: Path | None = None) -> RevisionSnapshot:
    """Return current monotonic revisions across all domains using ``PRAGMA data_version`` caching."""
    db_path = _db_path(root)
    db_key = _db_key(db_path)
    file_key = _stat_regular_file(db_path)
    if file_key is None:
        with _STATE_LOCK:
            stale = _READER_CACHE.pop(db_key, None)
            if stale is not None:
                _close_conn_quietly(stale.conn)
            return _merge_fallback(db_key, RevisionSnapshot())
    try:
        snapshot = _read_db_snapshot_cached(db_path, db_key, file_key)
    except (OSError, sqlite3.Error) as exc:
        _log.debug("Could not read store revisions from %s: %s", db_path, exc)
        snapshot = RevisionSnapshot()
    with _STATE_LOCK:
        return _merge_fallback(db_key, snapshot)


class RevisionTracker:
    """Track last-seen monotonic revisions so pollers skip redundant reloads."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        initial: RevisionSnapshot | None = None,
    ) -> None:
        self._root = Path(root) if root is not None else None
        self._seen: RevisionSnapshot | None = initial

    @property
    def seen(self) -> RevisionSnapshot | None:
        return self._seen

    def current(self) -> RevisionSnapshot:
        return current_revisions(self._root)

    def changed_domains(self, snapshot: RevisionSnapshot | None = None) -> tuple[str, ...]:
        latest = snapshot if snapshot is not None else self.current()
        if self._seen is None:
            return REVISION_DOMAINS
        return self._seen.changed_domains(latest)

    def has_changed(self, *domains: str, snapshot: RevisionSnapshot | None = None) -> bool:
        if domains:
            invalid = [d for d in domains if d not in _VALID_DOMAINS]
            if invalid:
                raise ValueError(
                    f"Unknown revision domain(s): {', '.join(invalid)} "
                    f"(expected one of {', '.join(REVISION_DOMAINS)})"
                )
        changed = self.changed_domains(snapshot)
        if not domains:
            return bool(changed)
        return any(domain in changed for domain in domains)

    def mark_seen(self, snapshot: RevisionSnapshot | None = None) -> RevisionSnapshot:
        latest = snapshot if snapshot is not None else self.current()
        self._seen = latest
        return latest
