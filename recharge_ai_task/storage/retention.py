"""Controlled retention policies, storage inspection, and safe cleanup."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import errno
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from ..config import config_dir
from .database import open_recharge_db, recharge_db_path, unified_transaction

_PROCESS_LOG_DIRS = ("session-runs", "terminal-status")
_SECONDS_PER_DAY = 86400.0


def _require_int(name: str, value: object, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}, got {value!r}")
    return value


@dataclass(frozen=True)
class RetentionPolicy:
    """Configurable retention bounds for local history and process logs."""

    activity_days: int = 30
    activity_max_rows: int = 10_000
    process_log_days: int = 7
    completed_queue_days: int = 30
    quota_history_days: int = 90
    prune_failed_tasks: bool = False
    prune_uncertain_deliveries: bool = False

    def __post_init__(self) -> None:
        _require_int("activity_days", self.activity_days, minimum=0)
        _require_int("activity_max_rows", self.activity_max_rows, minimum=1)
        _require_int("process_log_days", self.process_log_days, minimum=0)
        _require_int("completed_queue_days", self.completed_queue_days, minimum=0)
        _require_int("quota_history_days", self.quota_history_days, minimum=0)
        if not isinstance(self.prune_failed_tasks, bool):
            raise ValueError("prune_failed_tasks must be a bool")
        if not isinstance(self.prune_uncertain_deliveries, bool):
            raise ValueError("prune_uncertain_deliveries must be a bool")

    def to_dict(self) -> dict[str, int | bool]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> RetentionPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("retention_policy must be a JSON object")
        return cls(
            activity_days=data.get("activity_days", 30),
            activity_max_rows=data.get("activity_max_rows", 10_000),
            process_log_days=data.get("process_log_days", 7),
            completed_queue_days=data.get("completed_queue_days", 30),
            quota_history_days=data.get("quota_history_days", 90),
            prune_failed_tasks=data.get("prune_failed_tasks", False),
            prune_uncertain_deliveries=data.get("prune_uncertain_deliveries", False),
        )


@dataclass(frozen=True)
class StorageUsageSummary:
    """Snapshot of Recharge's local SQLite and process-log footprint."""

    db_path: Path
    db_bytes: int
    wal_bytes: int
    process_log_files: int
    process_log_bytes: int
    activity: int
    attempts: int
    followups_active: int
    followups_completed: int
    followups_failed: int
    followups_uncertain: int
    tasks_active: int
    tasks_completed: int
    tasks_uncertain: int
    idempotency_uncertain: int
    quota_observations: int
    watch_state: int
    pings: int

    def to_dict(self) -> dict[str, str | int]:
        data = asdict(self)
        data["db_path"] = str(self.db_path)
        return data


@dataclass(frozen=True)
class RetentionReport:
    """Counts of pruned and preserved items from a retention run."""

    activity_deleted: int
    completed_followups_deleted: int
    completed_tasks_deleted: int
    resolved_idempotency_deleted: int
    quota_observations_deleted: int
    process_logs_deleted: int
    bytes_reclaimed_estimate: int
    preserved_uncertain_count: int
    preserved_failed_count: int
    dry_run: bool

    def to_dict(self) -> dict[str, int | bool]:
        return asdict(self)


def _file_size(path: Path) -> int:
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    return int(st.st_size) if stat.S_ISREG(st.st_mode) else 0


def _iter_process_log_files(root: Path) -> list[tuple[Path, os.stat_result]]:
    items: list[tuple[Path, os.stat_result]] = []
    for dirname in _PROCESS_LOG_DIRS:
        base = root / dirname
        try:
            base_st = os.lstat(base)
        except OSError:
            continue
        if stat.S_ISLNK(base_st.st_mode) or not stat.S_ISDIR(base_st.st_mode):
            continue
        for current, dirnames, filenames in os.walk(base, followlinks=False):
            current_path = Path(current)
            # Never descend into symlinked subdirectories.
            dirnames[:] = [
                name for name in dirnames
                if not stat.S_ISLNK(os.lstat(current_path / name).st_mode)
            ]
            for filename in filenames:
                file_path = current_path / filename
                try:
                    st = os.lstat(file_path)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    continue
                items.append((file_path, st))
    return items


def _is_file_locked(path: Path) -> bool:
    if os.name != "posix":
        return False
    import fcntl

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return True
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _scalar(conn: sqlite3.Connection, query: str, params: tuple = ()) -> int:
    row = conn.execute(query, params).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        is not None
    )


def _load_policy_for_root(root: Path) -> RetentionPolicy:
    cfg_path = root / "config.json"
    if not cfg_path.is_file():
        return RetentionPolicy()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return RetentionPolicy.from_dict(data.get("retention_policy"))
    except (OSError, ValueError, TypeError):
        pass
    return RetentionPolicy()


def inspect_storage(root: Path | None = None) -> StorageUsageSummary:
    """Inspect SQLite table counts and process-log disk usage without creating files."""
    base = Path(root) if root is not None else config_dir()
    db_path = recharge_db_path(base)
    db_bytes = _file_size(db_path)
    wal_bytes = _file_size(Path(f"{db_path}-wal"))
    log_entries = _iter_process_log_files(base)
    process_log_files = len(log_entries)
    process_log_bytes = sum(int(st.st_size) for _path, st in log_entries)

    counts = {
        "activity": 0,
        "attempts": 0,
        "followups_active": 0,
        "followups_completed": 0,
        "followups_failed": 0,
        "followups_uncertain": 0,
        "tasks_active": 0,
        "tasks_completed": 0,
        "tasks_uncertain": 0,
        "idempotency_uncertain": 0,
        "quota_observations": 0,
        "watch_state": 0,
        "pings": 0,
    }
    if db_path.is_file():
        with closing(sqlite3.connect(db_path, timeout=5.0)) as conn:
            if _table_exists(conn, "activity"):
                counts["activity"] = _scalar(conn, "SELECT COUNT(*) FROM activity")
            if _table_exists(conn, "attempts"):
                counts["attempts"] = _scalar(conn, "SELECT COUNT(*) FROM attempts")
            if _table_exists(conn, "followups"):
                counts["followups_active"] = _scalar(
                    conn,
                    "SELECT COUNT(*) FROM followups WHERE status IN ('queued','dispatching','native_queued')",
                )
                counts["followups_completed"] = _scalar(
                    conn, "SELECT COUNT(*) FROM followups WHERE status='sent'"
                )
                counts["followups_failed"] = _scalar(
                    conn, "SELECT COUNT(*) FROM followups WHERE status='failed'"
                )
                counts["followups_uncertain"] = _scalar(
                    conn, "SELECT COUNT(*) FROM followups WHERE status='uncertain'"
                )
            if _table_exists(conn, "tasks"):
                counts["tasks_active"] = _scalar(
                    conn,
                    "SELECT COUNT(*) FROM tasks WHERE phase IN ('queued','creating','created','started')",
                )
                counts["tasks_completed"] = _scalar(
                    conn, "SELECT COUNT(*) FROM tasks WHERE phase='launched'"
                )
                counts["tasks_uncertain"] = _scalar(
                    conn, "SELECT COUNT(*) FROM tasks WHERE phase='uncertain'"
                )
            if _table_exists(conn, "idempotency_keys"):
                counts["idempotency_uncertain"] = _scalar(
                    conn, "SELECT COUNT(*) FROM idempotency_keys WHERE state='uncertain'"
                )
            if _table_exists(conn, "quota_observations"):
                counts["quota_observations"] = _scalar(conn, "SELECT COUNT(*) FROM quota_observations")
            if _table_exists(conn, "watch_state"):
                counts["watch_state"] = _scalar(conn, "SELECT COUNT(*) FROM watch_state")
            if _table_exists(conn, "pings"):
                counts["pings"] = _scalar(conn, "SELECT COUNT(*) FROM pings")

    return StorageUsageSummary(
        db_path=db_path,
        db_bytes=db_bytes,
        wal_bytes=wal_bytes,
        process_log_files=process_log_files,
        process_log_bytes=process_log_bytes,
        **counts,
    )


def apply_retention(
    policy: RetentionPolicy | None = None,
    *,
    root: Path | None = None,
    now: float | None = None,
    dry_run: bool = False,
    vacuum: bool = False,
    include_resolved_idempotency: bool = True,
) -> RetentionReport:
    """Apply ``policy`` safely while never deleting uncertain deliveries or active allowances."""
    base = Path(root) if root is not None else config_dir()
    active_policy = policy if policy is not None else _load_policy_for_root(base)
    now_ts = float(time.time() if now is None else now)

    cutoff_activity = now_ts - active_policy.activity_days * _SECONDS_PER_DAY
    cutoff_queue = now_ts - active_policy.completed_queue_days * _SECONDS_PER_DAY
    cutoff_quota = now_ts - active_policy.quota_history_days * _SECONDS_PER_DAY
    cutoff_logs = now_ts - active_policy.process_log_days * _SECONDS_PER_DAY

    db_path = recharge_db_path(base)
    db_before = _file_size(db_path)

    activity_deleted = 0
    completed_followups_deleted = 0
    completed_tasks_deleted = 0
    resolved_idempotency_deleted = 0
    quota_observations_deleted = 0
    preserved_uncertain = 0
    preserved_failed = 0

    if db_path.is_file():
        if dry_run:
            with closing(sqlite3.connect(db_path, timeout=5.0)) as conn:
                if _table_exists(conn, "activity"):
                    age_del = _scalar(conn, "SELECT COUNT(*) FROM activity WHERE created < ?", (cutoff_activity,))
                    remaining = _scalar(conn, "SELECT COUNT(*) FROM activity WHERE created >= ?", (cutoff_activity,))
                    overflow_del = max(0, remaining - active_policy.activity_max_rows)
                    activity_deleted = age_del + overflow_del
                if _table_exists(conn, "followups"):
                    followup_statuses = ("sent", "failed") if active_policy.prune_failed_tasks else ("sent",)
                    ph = ",".join("?" for _ in followup_statuses)
                    completed_followups_deleted = _scalar(
                        conn,
                        f"SELECT COUNT(*) FROM followups WHERE status IN ({ph}) AND updated_at < ?",
                        (*followup_statuses, cutoff_queue),
                    )
                    preserved_uncertain += _scalar(conn, "SELECT COUNT(*) FROM followups WHERE status='uncertain'")
                    preserved_failed += _scalar(conn, "SELECT COUNT(*) FROM followups WHERE status='failed'")
                    if active_policy.prune_failed_tasks:
                        preserved_failed -= _scalar(
                            conn,
                            "SELECT COUNT(*) FROM followups WHERE status='failed' AND updated_at < ?",
                            (cutoff_queue,),
                        )
                if _table_exists(conn, "tasks"):
                    completed_tasks_deleted = _scalar(
                        conn,
                        "SELECT COUNT(*) FROM tasks WHERE phase='launched' AND queued_at IS NOT NULL AND queued_at < ?",
                        (cutoff_queue,),
                    )
                    preserved_uncertain += _scalar(conn, "SELECT COUNT(*) FROM tasks WHERE phase='uncertain'")
                if _table_exists(conn, "quota_observations"):
                    quota_observations_deleted = _scalar(
                        conn,
                        "SELECT COUNT(*) FROM quota_observations WHERE observed_at < ?",
                        (cutoff_quota,),
                    )
                if _table_exists(conn, "idempotency_keys"):
                    if include_resolved_idempotency:
                        resolved_idempotency_deleted = _scalar(
                            conn,
                            "SELECT COUNT(*) FROM idempotency_keys "
                            "WHERE state IN ('accepted','rejected','cancelled') AND updated_at < ?",
                            (cutoff_queue,),
                        )
                    preserved_uncertain += _scalar(
                        conn, "SELECT COUNT(*) FROM idempotency_keys WHERE state='uncertain'"
                    )
        else:
            with unified_transaction(db_path) as conn:
                if _table_exists(conn, "activity"):
                    cur = conn.execute("DELETE FROM activity WHERE created < ?", (cutoff_activity,))
                    activity_deleted += cur.rowcount
                    cur = conn.execute(
                        "DELETE FROM activity WHERE id NOT IN ("
                        "SELECT id FROM activity ORDER BY id DESC LIMIT ?"
                        ")",
                        (active_policy.activity_max_rows,),
                    )
                    activity_deleted += cur.rowcount
                if _table_exists(conn, "followups"):
                    followup_statuses = ("sent", "failed") if active_policy.prune_failed_tasks else ("sent",)
                    ph = ",".join("?" for _ in followup_statuses)
                    cur = conn.execute(
                        f"DELETE FROM followups WHERE status IN ({ph}) AND updated_at < ?",
                        (*followup_statuses, cutoff_queue),
                    )
                    completed_followups_deleted = cur.rowcount
                    preserved_uncertain += _scalar(conn, "SELECT COUNT(*) FROM followups WHERE status='uncertain'")
                    preserved_failed += _scalar(conn, "SELECT COUNT(*) FROM followups WHERE status='failed'")
                if _table_exists(conn, "tasks"):
                    cur = conn.execute(
                        "DELETE FROM tasks WHERE phase='launched' AND queued_at IS NOT NULL AND queued_at < ?",
                        (cutoff_queue,),
                    )
                    completed_tasks_deleted = cur.rowcount
                    preserved_uncertain += _scalar(conn, "SELECT COUNT(*) FROM tasks WHERE phase='uncertain'")
                if _table_exists(conn, "quota_observations"):
                    cur = conn.execute(
                        "DELETE FROM quota_observations WHERE observed_at < ?",
                        (cutoff_quota,),
                    )
                    quota_observations_deleted = cur.rowcount
                if _table_exists(conn, "idempotency_keys"):
                    # Never delete reserved, dispatched, or uncertain records regardless of flags.
                    if include_resolved_idempotency:
                        cur = conn.execute(
                            "DELETE FROM idempotency_keys "
                            "WHERE state IN ('accepted','rejected','cancelled') AND updated_at < ?",
                            (cutoff_queue,),
                        )
                        resolved_idempotency_deleted = cur.rowcount
                    preserved_uncertain += _scalar(
                        conn, "SELECT COUNT(*) FROM idempotency_keys WHERE state='uncertain'"
                    )

            if vacuum:
                with closing(open_recharge_db(db_path, migrate_legacy=False)) as conn:
                    conn.execute("VACUUM")

    process_logs_deleted = 0
    reclaimed_bytes = 0
    for file_path, st in _iter_process_log_files(base):
        if st.st_mtime >= cutoff_logs:
            continue
        if _is_file_locked(file_path):
            continue
        process_logs_deleted += 1
        reclaimed_bytes += int(st.st_size)
        if not dry_run:
            try:
                file_path.unlink(missing_ok=True)
            except OSError:
                process_logs_deleted -= 1
                reclaimed_bytes -= int(st.st_size)

    if vacuum and not dry_run and db_path.is_file():
        db_after = _file_size(db_path)
        reclaimed_bytes += max(0, db_before - db_after)

    return RetentionReport(
        activity_deleted=activity_deleted,
        completed_followups_deleted=completed_followups_deleted,
        completed_tasks_deleted=completed_tasks_deleted,
        resolved_idempotency_deleted=resolved_idempotency_deleted,
        quota_observations_deleted=quota_observations_deleted,
        process_logs_deleted=process_logs_deleted,
        bytes_reclaimed_estimate=reclaimed_bytes,
        preserved_uncertain_count=preserved_uncertain,
        preserved_failed_count=max(0, preserved_failed),
        dry_run=dry_run,
    )
