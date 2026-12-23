"""Helpers that keep Recharge's local configuration, databases, and logs user-private."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import threading

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_GROUP_OTHER_MASK = 0o077
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
_INIT_CACHE_MAX = 128
_INIT_CACHE_LOCK = threading.Lock()
_INITIALIZED_SQLITE: dict[tuple[str, str, int, int, int], None] = {}
_SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` with mode ``0o700`` and tighten existing user-owned directories."""
    target = Path(path)
    if os.name != "posix":
        target.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        return target
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        target.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        try:
            st = os.lstat(target)
        except OSError:
            return target
    except OSError:
        target.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        return target
    if stat.S_ISLNK(st.st_mode):
        return target
    if not stat.S_ISDIR(st.st_mode):
        target.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        return target
    try:
        if st.st_uid == os.getuid() and (stat.S_IMODE(st.st_mode) & _GROUP_OTHER_MASK):
            os.chmod(target, _DIR_MODE)
    except OSError:
        pass
    return target


def ensure_private_file(path: Path) -> None:
    """Tighten an existing user-owned non-symlink regular file to mode ``0o600``."""
    if os.name != "posix":
        return
    target = Path(path)
    try:
        st = os.lstat(target)
        if (
            stat.S_ISREG(st.st_mode)
            and not stat.S_ISLNK(st.st_mode)
            and st.st_uid == os.getuid()
            and (stat.S_IMODE(st.st_mode) & _GROUP_OTHER_MASK)
        ):
            os.chmod(target, _FILE_MODE)
    except OSError:
        pass


def ensure_private_sqlite(path: Path) -> None:
    """Secure the parent directory, SQLite database file, and existing WAL/SHM/journal sidecars."""
    target = Path(path)
    ensure_private_dir(target.parent)
    ensure_private_file(target)
    raw = str(target)
    for suffix in _SQLITE_SIDECARS:
        ensure_private_file(Path(f"{raw}{suffix}"))


def _sqlite_init_key(store_tag: str, path: Path) -> tuple[str, str, int, int, int] | None:
    raw = os.fspath(path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        return None
    try:
        st = os.lstat(raw)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    mode = stat.S_IMODE(st.st_mode)
    if os.name == "posix" and (mode & _GROUP_OTHER_MASK):
        return None
    return (store_tag, os.path.abspath(raw), st.st_dev, st.st_ino, mode)


def is_sqlite_initialized(store_tag: str, path: Path) -> bool:
    """Return True if ``(store_tag, path, dev, ino, mode)`` is cached as initialized."""
    key = _sqlite_init_key(store_tag, path)
    if key is None:
        return False
    with _INIT_CACHE_LOCK:
        return key in _INITIALIZED_SQLITE


def mark_sqlite_initialized(store_tag: str, path: Path) -> None:
    """Record ``path`` as initialized for ``store_tag`` if it is a private regular file."""
    key = _sqlite_init_key(store_tag, path)
    if key is None:
        return
    with _INIT_CACHE_LOCK:
        _INITIALIZED_SQLITE.pop(key, None)
        _INITIALIZED_SQLITE[key] = None
        while len(_INITIALIZED_SQLITE) > _INIT_CACHE_MAX:
            _INITIALIZED_SQLITE.pop(next(iter(_INITIALIZED_SQLITE)))


def read_sqlite_user_version(path: Path) -> int | None:
    """Read SQLite ``PRAGMA user_version`` from the database header without locking.

    Returns ``None`` if the path is not a regular SQLite file or has a non-empty WAL.
    """
    raw = os.fspath(path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        return None
    try:
        st = os.lstat(raw)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size < 100:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(raw, flags)
        try:
            header = os.read(fd, 100)
        finally:
            os.close(fd)
    except OSError:
        return None
    if len(header) != 100 or header[:16] != _SQLITE_HEADER_MAGIC:
        return None
    if header[18] == 2 or header[19] == 2:
        try:
            if os.lstat(f"{raw}-wal").st_size > 0:
                return None
        except FileNotFoundError:
            pass
        except OSError:
            return None
    return int.from_bytes(header[60:64], "big")
