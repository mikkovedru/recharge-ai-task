"""Verify private POSIX filesystem permissions (0700 dirs, 0600 files) for Recharge state."""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat

import pytest

from recharge_ai_task import activity, config, delivery_policy, followup_queue, fs_security, ping_delivery, pings, projects, queued_chats, watch_state
from recharge_ai_task.targets import Target
from recharge_ai_task.watch import WatchState

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX file permission bits")


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@contextmanager
def _umask(value: int):
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


@contextmanager
def _restore_root_logging():
    root = logging.getLogger()
    previous_handlers = list(root.handlers)
    previous_level = root.level
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in previous_handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(previous_level)


def _create_empty_sqlite(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS sample (id INTEGER PRIMARY KEY)")
        db.commit()


def test_new_config_and_state_paths_are_private_under_022_umask():
    with _umask(0o022):
        cfg_dir = config.config_dir()
        assert _mode(cfg_dir) == 0o700

        config.AppConfig().save()
        assert _mode(cfg_dir / "config.json") == 0o600

        ledger = delivery_policy.UsageLedger()
        assert _mode(ledger.path) == 0o600

        act = activity.ActivityLog()
        assert _mode(act.path) == 0o600

        target = Target("thread", "t1", "Chat", provider="codex", instance="/tmp/codex")
        followup_queue.add_followup(target, text="Follow up")
        assert _mode(cfg_dir / "followups.sqlite") == 0o600

        queued_chats.snapshot("missing")
        assert _mode(cfg_dir / "new-chats.sqlite") == 0o600

        store = pings.PingStore()
        with closing(store._connect()) as conn:
            assert _mode(store.path) == 0o600
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{store.path}{suffix}")
                assert sidecar.exists()
                assert _mode(sidecar) == 0o600
        store.save(pings.PingConfig(id="p1", provider="codex", mode="auto_weekly"))
        assert _mode(store.path) == 0o600

        with closing(projects._database()):
            pass
        assert _mode(cfg_dir / "projects.sqlite") == 0o600

        state_file = cfg_dir / "watch-state" / "state.json"
        watch_state.save(state_file, WatchState())
        assert _mode(state_file.parent) == 0o700
        assert _mode(state_file) == 0o600

        sandbox = ping_delivery.ping_sandbox_dir()
        assert _mode(sandbox) == 0o700


def test_new_tray_log_is_private_under_022_umask():
    from recharge_ai_task import tray

    with _umask(0o022), _restore_root_logging():
        logging.getLogger().handlers.clear()
        tray._setup_logging()
        log_path = config.config_dir() / "tray.log"
        assert _mode(log_path.parent) == 0o700
        assert _mode(log_path) == 0o600


def test_existing_loose_dirs_and_config_are_tightened_on_access():
    cfg_dir = config.config_dir()
    cfg_file = cfg_dir / "config.json"
    cfg_file.write_text(json.dumps({"mode": "cli"}), encoding="utf-8")
    os.chmod(cfg_file, 0o644)
    os.chmod(cfg_dir, 0o755)

    assert _mode(cfg_dir) == 0o755
    assert _mode(cfg_file) == 0o644

    config.AppConfig.load()
    assert _mode(cfg_dir) == 0o700
    assert _mode(cfg_file) == 0o600

    sandbox = cfg_dir / "ping-sandbox"
    sandbox.mkdir(exist_ok=True)
    os.chmod(sandbox, 0o755)
    assert _mode(ping_delivery.ping_sandbox_dir()) == 0o700


def test_existing_loose_sqlite_dbs_and_sidecars_are_tightened_on_access(tmp_path):
    cfg_dir = config.config_dir()

    custom_delivery = tmp_path / "custom-delivery" / "delivery.sqlite"
    _create_empty_sqlite(custom_delivery)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{custom_delivery}{suffix}")
        sidecar.write_bytes(b"sidecar")
        os.chmod(sidecar, 0o644)
    os.chmod(custom_delivery, 0o644)
    os.chmod(custom_delivery.parent, 0o755)
    fs_security.ensure_private_sqlite(custom_delivery)
    assert _mode(custom_delivery.parent) == 0o700
    assert _mode(custom_delivery) == 0o600
    for suffix in ("-wal", "-shm", "-journal"):
        assert _mode(Path(f"{custom_delivery}{suffix}")) == 0o600

    os.chmod(custom_delivery.parent, 0o755)
    os.chmod(custom_delivery, 0o644)
    delivery_policy.UsageLedger(custom_delivery)
    assert _mode(custom_delivery.parent) == 0o700
    assert _mode(custom_delivery) == 0o600

    shared_delivery = cfg_dir / "delivery.sqlite"
    _create_empty_sqlite(shared_delivery)
    os.chmod(shared_delivery, 0o644)
    activity.ActivityLog()
    assert _mode(shared_delivery) == 0o600

    followups_db = cfg_dir / "followups.sqlite"
    _create_empty_sqlite(followups_db)
    os.chmod(followups_db, 0o644)
    with closing(followup_queue._db()):
        pass
    assert _mode(followups_db) == 0o600
    os.chmod(followups_db, 0o644)
    assert followup_queue.list_followups() == []
    assert _mode(followups_db) == 0o600

    new_chats_db = cfg_dir / "new-chats.sqlite"
    _create_empty_sqlite(new_chats_db)
    os.chmod(new_chats_db, 0o644)
    assert queued_chats.snapshot("missing") is None
    assert _mode(new_chats_db) == 0o600

    pings_db = cfg_dir / "pings.sqlite"
    store = pings.PingStore(pings_db)
    with closing(store._connect()) as conn:
        wal = Path(f"{pings_db}-wal")
        shm = Path(f"{pings_db}-shm")
        os.chmod(pings_db, 0o644)
        os.chmod(wal, 0o644)
        os.chmod(shm, 0o644)
        assert store.list_pings() == []
        assert _mode(pings_db) == 0o600
        assert _mode(wal) == 0o600
        assert _mode(shm) == 0o600

    projects_db = cfg_dir / "projects.sqlite"
    _create_empty_sqlite(projects_db)
    os.chmod(projects_db, 0o644)
    with closing(projects._database()):
        pass
    assert _mode(projects_db) == 0o600


def test_existing_loose_watch_state_and_tray_log_are_tightened_on_access():
    from recharge_ai_task import tray

    cfg_dir = config.config_dir()
    state_file = cfg_dir / "watch-state-abc.json"
    state_file.write_text(json.dumps({}), encoding="utf-8")
    os.chmod(state_file, 0o644)
    watch_state.load(state_file)
    assert _mode(state_file) == 0o600

    log_path = cfg_dir / "tray.log"
    log_path.write_text("existing\n", encoding="utf-8")
    os.chmod(log_path, 0o644)
    with _restore_root_logging():
        logging.getLogger().handlers.clear()
        tray._setup_logging()
    assert _mode(log_path) == 0o600


def test_symlinks_are_not_chmodded_through(tmp_path):
    target_dir = tmp_path / "target-dir"
    target_dir.mkdir(mode=0o755)
    os.chmod(target_dir, 0o755)
    link_dir = tmp_path / "link-dir"
    link_dir.symlink_to(target_dir)

    fs_security.ensure_private_dir(link_dir)
    assert _mode(target_dir) == 0o755

    target_file = tmp_path / "target.sqlite"
    target_file.write_bytes(b"data")
    os.chmod(target_file, 0o644)
    link_file = tmp_path / "link.sqlite"
    link_file.symlink_to(target_file)

    target_wal = tmp_path / "target.sqlite-wal"
    target_wal.write_bytes(b"wal")
    os.chmod(target_wal, 0o644)
    link_wal = tmp_path / "link.sqlite-wal"
    link_wal.symlink_to(target_wal)

    fs_security.ensure_private_file(link_file)
    assert _mode(target_file) == 0o644

    fs_security.ensure_private_sqlite(link_file)
    assert _mode(target_file) == 0o644
    assert _mode(target_wal) == 0o644


def test_skips_chmod_when_already_private_or_not_owner(tmp_path, monkeypatch):
    private_dir = tmp_path / "priv-dir"
    private_dir.mkdir(mode=0o700)
    os.chmod(private_dir, 0o700)
    private_file = private_dir / "priv.txt"
    private_file.write_text("ok", encoding="utf-8")
    os.chmod(private_file, 0o600)

    calls = []
    real_chmod = os.chmod
    monkeypatch.setattr(os, "chmod", lambda p, m: calls.append((p, m)) or real_chmod(p, m))

    fs_security.ensure_private_dir(private_dir)
    fs_security.ensure_private_file(private_file)
    assert calls == []

    loose_dir = tmp_path / "other-dir"
    loose_dir.mkdir(mode=0o755)
    os.chmod(loose_dir, 0o755)
    loose_file = loose_dir / "other.txt"
    loose_file.write_text("ok", encoding="utf-8")
    os.chmod(loose_file, 0o644)
    monkeypatch.setattr(os, "getuid", lambda: os.lstat(loose_file).st_uid + 1)
    calls.clear()

    fs_security.ensure_private_dir(loose_dir)
    fs_security.ensure_private_file(loose_file)
    assert calls == []
    assert _mode(loose_dir) == 0o755
    assert _mode(loose_file) == 0o644


def test_ignores_chmod_oserror_and_does_not_create_missing_sqlite(tmp_path, monkeypatch):
    loose_dir = tmp_path / "fat-dir"
    loose_dir.mkdir(mode=0o755)
    os.chmod(loose_dir, 0o755)
    loose_file = loose_dir / "fat.sqlite"
    loose_file.write_bytes(b"data")
    os.chmod(loose_file, 0o644)

    def _fail_chmod(_path, _mode):
        raise OSError("Operation not supported")

    monkeypatch.setattr(os, "chmod", _fail_chmod)
    fs_security.ensure_private_dir(loose_dir)
    fs_security.ensure_private_file(loose_file)
    fs_security.ensure_private_sqlite(loose_file)

    missing_db = tmp_path / "missing-dir" / "absent.sqlite"
    fs_security.ensure_private_sqlite(missing_db)
    assert missing_db.parent.is_dir()
    assert not missing_db.exists()
