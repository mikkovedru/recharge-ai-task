"""GTK-free background storage worker and immutable UI snapshot loaders."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
from types import MappingProxyType
from typing import Any

from .followup_store import FollowUpItem, list_followups, store_exists
from .storage.revisions import RevisionSnapshot, current_revisions


def _default_schedule_ui(callback: Callable[[], Any]) -> None:
    """Dispatch ``callback`` onto the GLib main loop if GTK is available, else inline."""
    try:
        from gi.repository import GLib
    except ImportError:
        callback()
        return

    def _run_once():
        callback()
        return False

    GLib.idle_add(_run_once)


@dataclass(frozen=True)
class TargetStorageSnapshot:
    """Immutable snapshot of target-table storage state published to the UI thread."""

    generation: int
    revisions: RevisionSnapshot
    followup_counts: Mapping[str, dict]
    one_use_states: Mapping[str, str]
    activity_rows: tuple[dict, ...]


@dataclass(frozen=True)
class RecipientStorageSnapshot:
    """Immutable snapshot of one recipient's follow-up, one-use, and activity state."""

    generation: int
    target_key: str
    followups: tuple[FollowUpItem, ...]
    one_use_state: str
    activity_rows: tuple[dict, ...]


@dataclass(frozen=True)
class _QueuedJob:
    key: str
    generation: int
    fn: Callable[[], Any]
    on_done: Callable[[Any], Any]
    on_error: Callable[[Exception], Any] | None


class StorageWorker:
    """Single-thread daemon worker with latest-wins coalescing keyed jobs.

    Submitting a newer job with an existing ``key`` drops any unstarted queued
    job for that key and invalidates the previous generation token so stale
    results are never delivered to ``on_done`` or ``on_error``.
    """

    def __init__(
        self,
        *,
        schedule_ui: Callable[[Callable[[], Any]], Any] | None = None,
        name: str = "recharge-ui-storage-worker",
    ) -> None:
        self._schedule_ui = _default_schedule_ui if schedule_ui is None else schedule_ui
        self._name = name
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: OrderedDict[str, _QueuedJob] = OrderedDict()
        self._generations: dict[str, int] = {}
        self._active = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def _ensure_started_locked(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()

    def latest_generation(self, key: str) -> int:
        with self._lock:
            return self._generations.get(key, 0)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def is_alive(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def submit(
        self,
        key: str,
        fn: Callable[[], Any],
        on_done: Callable[[Any], Any],
        on_error: Callable[[Exception], Any] | None = None,
    ) -> int:
        """Queue ``fn`` under ``key``, superseding any older pending/in-flight job."""
        with self._lock:
            if self._closed:
                return self._generations.get(key, 0)
            gen = self._generations.get(key, 0) + 1
            self._generations[key] = gen
            # Reinsert at end only if absent? Removing first guarantees fresh FIFO fairness.
            self._pending.pop(key, None)
            self._pending[key] = _QueuedJob(
                key=key,
                generation=gen,
                fn=fn,
                on_done=on_done,
                on_error=on_error,
            )
            self._ensure_started_locked()
            self._cond.notify_all()
            return gen

    def _is_current_locked(self, key: str, generation: int) -> bool:
        return (not self._closed) and self._generations.get(key) == generation

    def _deliver(self, job: _QueuedJob, *, result: Any = None, error: Exception | None = None) -> None:
        with self._lock:
            if not self._is_current_locked(job.key, job.generation):
                return

        def _apply() -> None:
            with self._lock:
                if not self._is_current_locked(job.key, job.generation):
                    return
            if error is not None:
                if job.on_error is not None:
                    job.on_error(error)
            else:
                job.on_done(result)

        self._schedule_ui(_apply)

    def _run(self) -> None:
        while True:
            with self._lock:
                while not self._pending and not self._closed:
                    self._cond.wait()
                if self._closed:
                    self._pending.clear()
                    self._active = False
                    self._cond.notify_all()
                    return
                _key, job = self._pending.popitem(last=False)
                self._active = True
            result = None
            error: Exception | None = None
            try:
                result = job.fn()
            except Exception as exc:
                error = exc
            finally:
                with self._lock:
                    stale = not self._is_current_locked(job.key, job.generation)
                if not stale:
                    self._deliver(job, result=result, error=error)
                with self._lock:
                    self._active = False
                    self._cond.notify_all()

    def flush(self, timeout: float = 2.0) -> bool:
        """Block until all queued and in-flight worker jobs have completed."""
        import time

        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            while self._pending or self._active:
                if self._closed:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def shutdown(self, *, wait: bool = False, timeout: float = 2.0) -> None:
        """Stop accepting jobs, drop pending work, and wake the daemon worker."""
        with self._lock:
            self._closed = True
            self._pending.clear()
            thread = self._thread
            self._cond.notify_all()
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, timeout))


def _summarize_followup_map(items: Sequence[FollowUpItem], allowed_keys: set[str] | None) -> dict[str, dict]:
    counts: dict[str, int] = {}
    issues: dict[str, str] = {}
    for item in items:
        if allowed_keys is not None and item.target_key not in allowed_keys:
            continue
        if item.status in {"queued", "dispatching", "native_queued"}:
            counts[item.target_key] = counts.get(item.target_key, 0) + 1
        if item.status in {"failed", "uncertain"} and issues.get(item.target_key) != "uncertain":
            issues[item.target_key] = item.status
    keys = set(counts) | set(issues)
    return {
        key: {"count": counts.get(key, 0), "issue": issues.get(key, "")}
        for key in keys
    }


def load_target_storage_snapshot(
    target_keys: Sequence[str],
    *,
    generation: int = 0,
    once_pairs: Sequence[tuple[str, str]] = (),
    activity_after: int = 0,
    activity_limit: int = 200,
    root: Path | None = None,
) -> TargetStorageSnapshot:
    """Load an immutable ``TargetStorageSnapshot`` on a background worker thread."""
    from .activity import ActivityLog
    from .delivery_policy import UsageLedger

    revisions = current_revisions(root)
    allowed = set(target_keys) if target_keys else None
    followup_counts: dict[str, dict] = {}
    if store_exists():
        try:
            followup_counts = _summarize_followup_map(list_followups(), allowed)
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            followup_counts = {}

    one_use_states: dict[str, str] = {}
    if once_pairs:
        try:
            raw_once = UsageLedger().once_states(list(once_pairs))
            for pair, state in raw_once.items():
                key = pair[0] if isinstance(pair, tuple) else str(pair)
                one_use_states[key] = str(state)
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            one_use_states = {}

    activity_rows: tuple[dict, ...] = ()
    try:
        activity_rows = tuple(ActivityLog().read(activity_after, activity_limit))
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        activity_rows = ()

    return TargetStorageSnapshot(
        generation=generation,
        revisions=revisions,
        followup_counts=MappingProxyType(followup_counts),
        one_use_states=MappingProxyType(one_use_states),
        activity_rows=activity_rows,
    )


def load_recipient_storage_snapshot(
    target_key: str,
    *,
    generation: int = 0,
    once_token: str = "",
    activity_after: int = 0,
    activity_limit: int = 200,
    root: Path | None = None,
) -> RecipientStorageSnapshot:
    """Load an immutable ``RecipientStorageSnapshot`` for one target off the UI thread."""
    from .activity import ActivityLog
    from .delivery_policy import UsageLedger

    followups: tuple[FollowUpItem, ...] = ()
    if target_key and store_exists():
        try:
            followups = tuple(list_followups(target_key))
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            followups = ()

    one_use_state = ""
    if target_key and once_token:
        try:
            one_use_state = str(UsageLedger().once_state(target_key, once_token) or "")
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            one_use_state = ""

    activity_rows: tuple[dict, ...] = ()
    try:
        rows = ActivityLog().read(activity_after, activity_limit)
        if target_key and any("target_key" in r for r in rows):
            activity_rows = tuple(r for r in rows if r.get("target_key") == target_key)
        else:
            activity_rows = tuple(rows)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        activity_rows = ()

    return RecipientStorageSnapshot(
        generation=generation,
        target_key=target_key,
        followups=followups,
        one_use_state=one_use_state,
        activity_rows=activity_rows,
    )


def load_recipient_cache_bundle(
    *,
    generation: int = 0,
    target_key: str = "",
    once_pairs: Sequence[tuple[str, str]] = (),
    root: Path | None = None,
) -> dict[str, Any]:
    """Load revisions, usage snapshot, follow-ups grouped by key, and one-use states off-thread."""
    from .delivery_policy import UsageLedger

    revisions = current_revisions(root)
    usage: dict = {}
    ledger_error = ""
    once_states: dict = {}
    ledger = None
    try:
        ledger = UsageLedger()
        usage = ledger.snapshot()
    except Exception as exc:
        ledger_error = f"Cannot read delivery allowances: {exc}"

    if once_pairs and ledger is not None and not ledger_error:
        try:
            once_states = dict(ledger.once_states(list(once_pairs)))
        except Exception:
            once_states = {}

    followups_by_key: dict[str, list[FollowUpItem]] = {}
    if store_exists():
        try:
            for item in list_followups():
                followups_by_key.setdefault(item.target_key, []).append(item)
        except Exception:
            pass

    recipient_snapshot = None
    if target_key:
        token = next((tok for k, tok in once_pairs if k == target_key), "")
        recipient_snapshot = RecipientStorageSnapshot(
            generation=generation,
            target_key=target_key,
            followups=tuple(followups_by_key.get(target_key, ())),
            one_use_state=str(once_states.get((target_key, token), "") if token else ""),
            activity_rows=(),
        )

    return {
        "generation": generation,
        "revisions": revisions,
        "usage": usage,
        "ledger_error": ledger_error,
        "once_states": once_states,
        "followups_by_key": followups_by_key,
        "recipient_snapshot": recipient_snapshot,
    }


__all__ = [
    "RecipientStorageSnapshot",
    "StorageWorker",
    "TargetStorageSnapshot",
    "load_recipient_cache_bundle",
    "load_recipient_storage_snapshot",
    "load_target_storage_snapshot",
]
