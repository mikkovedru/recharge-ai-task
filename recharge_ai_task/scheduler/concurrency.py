"""Bounded, capability-aware concurrency coordinator for independent deliveries."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import threading
from typing import TypeVar

from ..domain.errors import UnsupportedCapability
from ..provider_registry import get_provider_adapter
from ..pty_backend import StopEvent
from ..targets import Target

_T = TypeVar("_T")

DELIVERY_CHANNELS: tuple[str, ...] = ("desktop_automation", "native_ipc", "headless")
_GLOBAL_DESKTOP_LOCK = threading.BoundedSemaphore(1)
_CANCELLED = object()


@dataclass(frozen=True)
class ConcurrencyPolicy:
    """Bounded concurrency limits enforcing desktop and per-session safety."""

    desktop_automation: int = 1
    per_session: int = 1
    native_ipc: int = 2
    headless: int = 2
    per_provider_max: int = 4

    def __post_init__(self) -> None:
        for name in (
            "desktop_automation",
            "per_session",
            "native_ipc",
            "headless",
            "per_provider_max",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be an integer >= 1, got {value!r}")
        if self.desktop_automation != 1:
            raise ValueError(
                "desktop_automation must be 1 to serialize focus and keyboard automation, "
                f"got {self.desktop_automation}"
            )
        if self.per_session != 1:
            raise ValueError(
                "per_session must be 1 to prevent overlapping deliveries to the same session, "
                f"got {self.per_session}"
            )

    @classmethod
    def from_max_concurrent(cls, limit: int) -> ConcurrencyPolicy:
        """Build a policy clamping concurrent native IPC and headless delivery to ``1..4``."""
        bounded = max(1, min(4, int(limit)))
        return cls(
            desktop_automation=1,
            per_session=1,
            native_ipc=bounded,
            headless=bounded,
            per_provider_max=max(4, bounded),
        )


def session_key_for(target: Target) -> str:
    """Return the serialization identity for a target (tracking key when hydrated)."""
    return target.tracking_key or target.key


def delivery_channel_for(target: Target) -> str:
    """Classify ``target`` into ``desktop_automation``, ``native_ipc``, or ``headless``."""
    if target.kind == "window":
        return "desktop_automation"
    if target.provider == "antigravity" and target.kind == "session":
        try:
            from ..session_delivery import is_antigravity_desktop_session

            if is_antigravity_desktop_session(target):
                return "desktop_automation"
        except (OSError, ValueError, RuntimeError):
            return "desktop_automation"
    if target.new_chat is not None or target.kind == "new_chat":
        if target.provider == "codex":
            return "native_ipc"
        if target.provider in ("opencode", "gemini"):
            return "headless"
        if target.provider == "antigravity":
            try:
                from ..session_delivery import is_antigravity_desktop_session

                if is_antigravity_desktop_session(target):
                    return "desktop_automation"
            except (OSError, ValueError, RuntimeError):
                return "desktop_automation"
            return "headless"
        return "desktop_automation"
    try:
        adapter = get_provider_adapter(target.provider)
        mode = adapter.build_delivery_mode(target.kind)
    except UnsupportedCapability:
        return "desktop_automation"
    if mode == "desktop_ipc":
        return "native_ipc"
    if mode == "headless":
        return "headless"
    return "desktop_automation"


class _RefCountedLock:
    __slots__ = ("lock", "refs")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.refs = 0


class DeliveryCoordinator:
    """Coordinate bounded delivery execution with deterministic lock ordering.

    Locks are always acquired in strict order ``provider -> channel -> session``
    and released in reverse order so mixed desktop, IPC, and headless batches
    cannot deadlock. ``desktop_automation`` uses a process-global semaphore of 1
    to prevent overlapping focus or keyboard input across workers.
    """

    def __init__(self, policy: ConcurrencyPolicy | None = None) -> None:
        self.policy = policy if policy is not None else ConcurrencyPolicy()
        self._lock = threading.Lock()
        self._provider_sems: dict[str, threading.BoundedSemaphore] = {}
        self._channel_sems: dict[str, threading.BoundedSemaphore] = {
            "desktop_automation": _GLOBAL_DESKTOP_LOCK,
            "native_ipc": threading.BoundedSemaphore(self.policy.native_ipc),
            "headless": threading.BoundedSemaphore(self.policy.headless),
        }
        self._session_locks: dict[str, _RefCountedLock] = {}

    @property
    def active_session_lock_count(self) -> int:
        with self._lock:
            return len(self._session_locks)

    def _get_provider_sem(self, provider: str) -> threading.BoundedSemaphore:
        key = str(provider or "unknown")
        with self._lock:
            sem = self._provider_sems.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(self.policy.per_provider_max)
                self._provider_sems[key] = sem
            return sem

    def _get_channel_sem(self, channel: str) -> threading.BoundedSemaphore:
        return self._channel_sems.get(channel, _GLOBAL_DESKTOP_LOCK)

    def _acquire_session(self, session_key: str) -> _RefCountedLock:
        with self._lock:
            entry = self._session_locks.get(session_key)
            if entry is None:
                entry = _RefCountedLock()
                self._session_locks[session_key] = entry
            entry.refs += 1
        try:
            entry.lock.acquire()
        except BaseException:
            self._drop_session_ref(session_key, entry)
            raise
        return entry

    def _drop_session_ref(self, session_key: str, entry: _RefCountedLock) -> None:
        with self._lock:
            entry.refs -= 1
            if entry.refs <= 0 and self._session_locks.get(session_key) is entry:
                self._session_locks.pop(session_key, None)

    def _release_session(self, session_key: str, entry: _RefCountedLock) -> None:
        try:
            entry.lock.release()
        finally:
            self._drop_session_ref(session_key, entry)

    @contextmanager
    def acquire(self, target: Target, *, channel: str | None = None) -> Iterator[str]:
        """Acquire ``provider -> channel -> session`` locks for ``target``."""
        resolved_channel = channel if channel is not None else delivery_channel_for(target)
        session_key = session_key_for(target)
        provider_sem = self._get_provider_sem(target.provider)
        channel_sem = self._get_channel_sem(resolved_channel)

        provider_sem.acquire()
        try:
            channel_sem.acquire()
            try:
                session_entry = self._acquire_session(session_key)
                try:
                    yield resolved_channel
                finally:
                    self._release_session(session_key, session_entry)
            finally:
                channel_sem.release()
        finally:
            provider_sem.release()

    def _effective_max_concurrency(
        self,
        items: Sequence[Target],
        channels: Sequence[str],
    ) -> int:
        if len(items) <= 1:
            return 1
        unique_sessions = len({session_key_for(item) for item in items})
        if unique_sessions <= 1:
            return 1
        channel_counts: dict[str, int] = {}
        provider_counts: dict[str, int] = {}
        for item, channel in zip(items, channels):
            channel_counts[channel] = channel_counts.get(channel, 0) + 1
            provider = str(item.provider or "unknown")
            provider_counts[provider] = provider_counts.get(provider, 0) + 1
        channel_cap = (
            min(channel_counts.get("desktop_automation", 0), self.policy.desktop_automation)
            + min(channel_counts.get("native_ipc", 0), self.policy.native_ipc)
            + min(channel_counts.get("headless", 0), self.policy.headless)
        )
        provider_cap = sum(
            min(count, self.policy.per_provider_max) for count in provider_counts.values()
        )
        return max(1, min(len(items), unique_sessions, channel_cap, provider_cap))

    def execute_batch(
        self,
        items: Sequence[Target],
        worker: Callable[[Target], _T],
        *,
        stop: StopEvent | threading.Event | None = None,
        on_result: Callable[[Target, _T], None] | None = None,
    ) -> list[tuple[Target, _T]]:
        """Execute ``worker`` for each target under capability-aware bounds.

        Runs inline when ``len(items) <= 1`` or effective concurrency is 1.
        Results are returned in deterministic input order; ``on_result`` is
        invoked under a lock as each result arrives.
        """
        batch = list(items)
        if not batch:
            return []
        channels = [delivery_channel_for(item) for item in batch]
        effective_max = self._effective_max_concurrency(batch, channels)
        if effective_max <= 1:
            results: list[tuple[Target, _T]] = []
            for target, channel in zip(batch, channels):
                if stop is not None and stop.is_set():
                    break
                with self.acquire(target, channel=channel):
                    if stop is not None and stop.is_set():
                        break
                    value = worker(target)
                results.append((target, value))
                if on_result is not None:
                    on_result(target, value)
            return results

        callback_lock = threading.Lock()
        ordered: dict[int, tuple[Target, _T]] = {}

        def _run_one(index: int, target: Target, channel: str) -> tuple[int, Target, object]:
            if stop is not None and stop.is_set():
                return index, target, _CANCELLED
            with self.acquire(target, channel=channel):
                if stop is not None and stop.is_set():
                    return index, target, _CANCELLED
                value = worker(target)
            if on_result is not None:
                with callback_lock:
                    on_result(target, value)
            return index, target, value

        first_error: BaseException | None = None
        with ThreadPoolExecutor(
            max_workers=effective_max,
            thread_name_prefix="recharge-delivery",
        ) as executor:
            futures = [
                executor.submit(_run_one, idx, target, channel)
                for idx, (target, channel) in enumerate(zip(batch, channels))
            ]
            for fut in futures:
                try:
                    idx, target, value = fut.result()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                    continue
                if value is not _CANCELLED:
                    ordered[idx] = (target, value)  # type: ignore[assignment]
        if first_error is not None:
            raise first_error
        return [ordered[idx] for idx in range(len(batch)) if idx in ordered]
