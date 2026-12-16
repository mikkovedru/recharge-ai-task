"""Stray Codex state files must not hide saved chats."""
import sqlite3
from contextlib import closing

from recharge_ai_task.targets import _saved_threads


def _state(path, title):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE threads (id TEXT, title TEXT, archived INTEGER, cwd TEXT, updated_at INTEGER)")
        db.execute("INSERT INTO threads VALUES ('t1', ?, 0, '/work', 1)", (title,))
        db.commit()


def test_saved_threads_ignore_non_numeric_state_copies(tmp_path):
    _state(tmp_path / "state_5.sqlite", "Current chat")
    _state(tmp_path / "state_5.backup.sqlite", "Backup copy")
    (tmp_path / "state_old.sqlite").write_bytes(b"")
    records = _saved_threads(tmp_path)
    assert [record["title"] for record in records] == ["Current chat"]
