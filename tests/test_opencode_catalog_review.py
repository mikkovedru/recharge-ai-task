"""Exact OpenCode catalog identities and unfinished-turn status."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import time

import pytest

from recharge_ai_task import session_catalog


def legacy_sessions(tmp_path):
    home = tmp_path / "opencode"
    folder = home / "storage" / "session" / "project"
    folder.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    for session_id in ("ses_first", "ses_second"):
        (folder / f"{session_id}.json").write_text(json.dumps({
            "id": session_id, "title": session_id, "directory": str(repo),
        }), encoding="utf-8")
    return home


def test_legacy_sessions_validate_by_exact_id_when_multiple_exist(tmp_path):
    home = legacy_sessions(tmp_path)
    found = session_catalog._read_opencode_sessions(home)
    assert len(found) == 2
    for target in found:
        matches = session_catalog._read_opencode_sessions(home, session_id=target.id)
        assert [item.id for item in matches] == [target.id]
        assert session_catalog.validate_session(target) == target


def test_legacy_validation_rejects_another_endpoint_and_changed_project(tmp_path):
    home = legacy_sessions(tmp_path)
    first, second = session_catalog._read_opencode_sessions(home)
    with pytest.raises(ValueError):
        session_catalog.validate_session(replace(first, endpoint=second.endpoint))
    with pytest.raises(ValueError):
        session_catalog.validate_session(replace(first, cwd=str(tmp_path)))
    with pytest.raises(ValueError):
        session_catalog.validate_session(replace(first, id="ses_missing"))


def test_legacy_validation_rejects_forged_file_outside_session_tree(tmp_path):
    home = legacy_sessions(tmp_path)
    target = session_catalog._read_opencode_sessions(home)[0]
    source = home / "forged.json"
    source.write_text(json.dumps({"id": target.id, "directory": target.cwd}), encoding="utf-8")
    with pytest.raises(ValueError, match="provider profile"):
        session_catalog.validate_session(replace(target, endpoint=str(source)))


def test_legacy_validation_rejects_symlink_endpoint(tmp_path):
    home = legacy_sessions(tmp_path)
    target = session_catalog._read_opencode_sessions(home)[0]
    link = home / "storage" / "session" / "project" / "alias.json"
    try:
        link.symlink_to(target.endpoint)
    except OSError:
        pytest.skip("Symlinks are unavailable")
    with pytest.raises(ValueError, match="provider profile"):
        session_catalog.validate_session(replace(target, endpoint=str(link)))


@pytest.mark.parametrize("elapsed", [1, 180, 3600])
def test_unfinished_v2_turn_stays_running_without_an_idle_record(tmp_path, elapsed):
    home = tmp_path / "opencode"
    home.mkdir()
    updated = int((time.time() - elapsed) * 1000)
    with closing(sqlite3.connect(home / "opencode.db")) as db, db:
        db.execute("""CREATE TABLE session_v2 (
            id TEXT, directory TEXT, title TEXT, time_created INTEGER,
            time_updated INTEGER, time_idle INTEGER, idle_outcome TEXT)""")
        db.execute("CREATE TABLE session_message (session_id TEXT, type TEXT, time_created INTEGER, data TEXT)")
        for session_id in ("ses_running", "ses_empty", "ses_finished"):
            db.execute("INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?)", (
                session_id, str(tmp_path), session_id, updated, updated,
                updated if session_id == "ses_finished" else None,
                "succeeded" if session_id == "ses_finished" else None))
        for session_id in ("ses_running", "ses_finished"):
            db.execute("INSERT INTO session_message VALUES (?, 'user', ?, ?)", (
                session_id, updated, json.dumps({"text": "Work for several minutes"})))
    statuses = {target.id: target.task_status for target in session_catalog._read_opencode_sessions(home)}
    assert statuses == {"ses_running": "Running", "ses_empty": "Saved", "ses_finished": "Saved"}
