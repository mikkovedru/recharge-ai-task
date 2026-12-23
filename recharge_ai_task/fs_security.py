"""Helpers that keep Recharge's local configuration, databases, and logs user-private."""

from __future__ import annotations

import os
from pathlib import Path
import stat

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_GROUP_OTHER_MASK = 0o077
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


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
