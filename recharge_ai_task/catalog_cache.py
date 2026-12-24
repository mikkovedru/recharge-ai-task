"""Bounded LRU transcript cache, head/tail reader, and inventory revision tracking."""
from __future__ import annotations

from collections import OrderedDict
import json
from pathlib import Path
import threading

CACHE_MAX_ENTRIES = 10000
INVENTORY_FP_MAX = 64
DEFAULT_TRANSCRIPT_CHUNK_BYTES = 256 * 1024

_default_inventory_fingerprints: dict[tuple[str, str], tuple] = {}
_default_inventory_fp_lock = threading.Lock()


def cache_get(cache: OrderedDict, lock: threading.Lock, key, signature):
    """Look up ``key`` in a signature-keyed LRU ``OrderedDict``; return ``(hit, value)``."""
    with lock:
        cached = cache.get(key)
        if cached and cached[0] == signature:
            cache.move_to_end(key)
            return True, cached[1]
    return False, None


def cache_set(
    cache: OrderedDict,
    lock: threading.Lock,
    key,
    signature,
    value,
    *,
    max_entries: int = CACHE_MAX_ENTRIES,
) -> None:
    """Insert or refresh ``key`` in a bounded LRU ``OrderedDict``."""
    with lock:
        cache[key] = (signature, value)
        cache.move_to_end(key)
        while cache and len(cache) > max_entries:
            cache.popitem(last=False)


class BoundedLRUCache:
    """Thread-safe bounded LRU cache keyed by ``(key, signature)``."""

    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES):
        self.max_entries = max_entries
        self._entries: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key, signature):
        return cache_get(self._entries, self._lock, key, signature)

    def set(self, key, signature, value) -> None:
        cache_set(self._entries, self._lock, key, signature, value, max_entries=self.max_entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def build_index_signature(provider: str, *, claude_index=None, muse_index=None) -> tuple | None:
    """Build the cache-invalidation tuple for provider sidecar index metadata."""
    if provider == "claude" and isinstance(claude_index, dict):
        return (
            claude_index.get("customTitle"),
            claude_index.get("summary"),
            claude_index.get("firstPrompt"),
            claude_index.get("projectPath"),
            claude_index.get("modified"),
        )
    if provider == "muse" and isinstance(muse_index, dict):
        return (
            muse_index.get("workspace_root"),
            muse_index.get("session_name"),
            muse_index.get("logged_session_name"),
            muse_index.get("effective_long_title"),
            muse_index.get("title"),
            muse_index.get("msp_title"),
            muse_index.get("first_user_prompt"),
            muse_index.get("msp_first_user_prompt"),
            muse_index.get("updated_at_us"),
            muse_index.get("msp_updated_at_us"),
            muse_index.get("msp_last_activity_at_us"),
        )
    return None


def read_transcript_records(path: Path, *, chunk_bytes: int = DEFAULT_TRANSCRIPT_CHUNK_BYTES):
    """Yield decoded JSON objects from only the head and tail chunks of a JSONL file.

    Session files can contain gigabytes of tool output. Metadata lives near the
    start; recent names and status live at the end.
    """
    path = Path(path)
    with path.open("rb") as stream:
        head = stream.read(chunk_bytes)
        stream.seek(0, 2)
        size = stream.tell()
        if size > len(head):
            stream.seek(max(len(head), size - chunk_bytes))
            tail = stream.read().split(b"\n", 1)[-1]
        else:
            tail = b""
    for line in (head + b"\n" + tail).splitlines():
        try:
            value = json.loads(line)
        except (ValueError, UnicodeError):
            continue  # Includes a partially written last record.
        if isinstance(value, dict):
            yield value


def inventory_root(root: Path | None) -> Path:
    """Resolve the configuration root used for inventory revision tracking."""
    if root is not None:
        return Path(root)
    from ._migration import environment_value
    explicit = environment_value("CONFIG_DIR")
    return Path(explicit).expanduser() if explicit else Path.home() / ".recharge-ai-task"


def inventory_fingerprint(targets) -> tuple:
    """Compute a deterministic metadata fingerprint across discovered targets."""
    return tuple(
        sorted(
            (t.key, t.title, t.task_status, t.goal_status, t.status, t.last_active_at, t.cwd)
            for t in targets
        )
    )


def record_inventory_refresh(
    targets,
    *,
    scope: str = "all",
    root: Path | None = None,
    fingerprints: dict[tuple[str, str], tuple] | None = None,
    lock: threading.Lock | None = None,
    max_entries: int = INVENTORY_FP_MAX,
) -> int | None:
    """Bump the ``inventory`` revision when fresh target metadata differs from the last snapshot.

    Uses ``persist_if_exists=True`` so read-only calls and tests without an
    initialized ``recharge.sqlite`` never force database creation.
    """
    from .storage.revisions import bump_revision

    resolved_root = inventory_root(root)
    key = (str(resolved_root.resolve(strict=False)), str(scope))
    fp = inventory_fingerprint(targets)
    store = _default_inventory_fingerprints if fingerprints is None else fingerprints
    store_lock = _default_inventory_fp_lock if lock is None else lock
    with store_lock:
        if store.get(key) == fp:
            return None
        store[key] = fp
        while len(store) > max_entries:
            store.pop(next(iter(store)))
    try:
        return bump_revision("inventory", root=resolved_root, persist_if_exists=True)
    except Exception:
        return None
