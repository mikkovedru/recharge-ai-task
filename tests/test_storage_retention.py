"""Tests for retention policies, storage inspection, and safe cleanup (Review item 5.3)."""

from __future__ import annotations

from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import time

import pytest

from recharge_ai_task import activity, cli
from recharge_ai_task.config import AppConfig
from recharge_ai_task.storage import (
    RetentionPolicy,
    apply_retention,
    inspect_storage,
    open_recharge_db,
)
from recharge_ai_task.targets import Target

DAY = 86400.0
NOW = 1_800_000_000.0


def _seed_storage(cfg: Path) -> dict[str, Path]:
    old = NOW - 45 * DAY
    recent = NOW - 2 * DAY
    old_quota = NOW - 120 * DAY
    old_log_time = NOW - 15 * DAY
    recent_log_time = NOW - 1 * DAY

    with closing(open_recharge_db(cfg / "recharge.sqlite")) as conn, conn:
        # Activity: 1 expired, 4 recent (so max_rows=2 trims 2 more).
        conn.execute(
            "INSERT INTO activity(created,title,source,action,status,detail,message,project_name,provider) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (old, "old", "manual", "prompt", "accepted", "", "", "", "codex"),
        )
        for i in range(4):
            conn.execute(
                "INSERT INTO activity(created,title,source,action,status,detail,message,project_name,provider) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (recent + i, f"recent-{i}", "manual", "prompt", "accepted", "", "", "", "codex"),
            )

        # Attempts & custom_once: must NEVER be pruned by retention.
        conn.execute(
            "INSERT INTO attempts(id,target,action,state,detail,created,owner_pid,owner_created_at) "
            "VALUES (1,'t1','prompt','sent','ok',?,NULL,NULL)",
            (old,),
        )
        conn.execute(
            "INSERT INTO custom_once(target,token,attempt,state,owner_pid,owner_created_at) "
            "VALUES ('t1','tok-1',1,'sent',NULL,NULL)"
        )

        # Follow-ups: old sent (pruned), recent sent (kept), old failed (kept unless opted in),
        # old uncertain (NEVER pruned), old queued/dispatching/native_queued (NEVER pruned).
        followups = [
            ("f-old-sent", "sent", old),
            ("f-rec-sent", "sent", recent),
            ("f-old-fail", "failed", old),
            ("f-old-unc", "uncertain", old),
            ("f-old-queued", "queued", old),
            ("f-old-disp", "dispatching", old),
            ("f-old-nat", "native_queued", old),
        ]
        for fid, status, ts in followups:
            conn.execute(
                "INSERT INTO followups(id,target_key,provider,kind,trigger,text,delivery_mode,position,"
                "status,native_id,detail,created_at,updated_at) "
                "VALUES (?,'t1','codex','message','after_turn','msg','watched',0,?,'','',?,?)",
                (fid, status, ts, ts),
            )

        # Tasks: old launched (pruned), null-timestamp launched (kept), recent launched (kept),
        # old uncertain (NEVER pruned), old active phases (NEVER pruned).
        tasks = [
            ("k-old-launch", "launched", old),
            ("k-null-launch", "launched", None),
            ("k-rec-launch", "launched", recent),
            ("k-old-unc", "uncertain", old),
            ("k-old-queued", "queued", old),
            ("k-old-started", "started", old),
        ]
        for key, phase, ts in tasks:
            conn.execute(
                "INSERT INTO tasks(key,phase,actual,completed,detail,owner,owner_created_at,queued_at) "
                "VALUES (?,?,NULL,'[]','',NULL,NULL,?)",
                (key, phase, ts),
            )

        # Quota observations: 1 old (pruned), 1 recent (kept).
        conn.execute(
            "INSERT INTO quota_observations(provider,profile,observed_at,resets_at,payload_json) "
            "VALUES ('codex','p',?,NULL,'{}')",
            (old_quota,),
        )
        conn.execute(
            "INSERT INTO quota_observations(provider,profile,observed_at,resets_at,payload_json) "
            "VALUES ('codex','p',?,NULL,'{}')",
            (recent,),
        )

        # Idempotency keys: old accepted/rejected/cancelled (pruned when allowed),
        # old reserved/dispatched/uncertain (NEVER pruned), recent accepted (kept).
        idem_rows = [
            ("id-old-acc", "accepted", old),
            ("id-old-rej", "rejected", old),
            ("id-old-can", "cancelled", old),
            ("id-old-unc", "uncertain", old),
            ("id-old-res", "reserved", old),
            ("id-old-dis", "dispatched", old),
            ("id-rec-acc", "accepted", recent),
        ]
        for ikey, state, ts in idem_rows:
            conn.execute(
                "INSERT INTO idempotency_keys(idempotency_key,scope_key,provider,profile,session_key,"
                "recovery_cycle,action,state,created_at,updated_at) "
                "VALUES (?,?,'codex','p','t1','c','prompt',?,?,?)",
                (ikey, f"s-{ikey}", state, ts, ts),
            )

        conn.execute(
            "INSERT INTO watch_state(mode,provider,profile,payload_json,updated_at) VALUES ('desktop','codex','p','{}',?)",
            (old,),
        )
        conn.execute(
            "INSERT INTO pings(id,provider,mode,message,created_at,updated_at) VALUES ('p1','codex','auto_weekly','ok',?,?)",
            (old, old),
        )

    runs_dir = cfg / "session-runs"
    runs_dir.mkdir(parents=True)
    status_dir = cfg / "terminal-status"
    status_dir.mkdir(parents=True)

    old_log = runs_dir / "old.log"
    old_log.write_text("old-run-data", encoding="utf-8")
    os.utime(old_log, (old_log_time, old_log_time))

    recent_log = runs_dir / "recent.log"
    recent_log.write_text("recent", encoding="utf-8")
    os.utime(recent_log, (recent_log_time, recent_log_time))

    locked_log = runs_dir / "locked.log"
    locked_log.write_text("locked-old", encoding="utf-8")
    os.utime(locked_log, (old_log_time, old_log_time))

    old_status = status_dir / "old.json"
    old_status.write_text("{}", encoding="utf-8")
    os.utime(old_status, (old_log_time, old_log_time))

    outside = cfg / "outside.log"
    outside.write_text("keep-me", encoding="utf-8")
    os.utime(outside, (old_log_time, old_log_time))
    sym_log = runs_dir / "sym.log"
    sym_log.symlink_to(outside)

    return {"old_log": old_log, "recent_log": recent_log, "locked_log": locked_log, "old_status": old_status, "outside": outside}


def test_retention_policy_validation_and_config_round_trip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    assert AppConfig().effective_retention_policy() == RetentionPolicy()

    policy = RetentionPolicy(activity_days=14, activity_max_rows=500, process_log_days=3, prune_failed_tasks=True)
    AppConfig(retention_policy=policy.to_dict()).save()
    assert AppConfig.load().effective_retention_policy() == policy

    for bad in ({"activity_days": -1}, {"activity_max_rows": 0}, {"process_log_days": True}, {"prune_failed_tasks": "yes"}):
        with pytest.raises(ValueError):
            RetentionPolicy.from_dict(bad)
    with pytest.raises(ValueError):
        RetentionPolicy.from_dict("not-a-dict")


def test_activity_log_respects_configured_max_rows(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    AppConfig(retention_policy=RetentionPolicy(activity_max_rows=3).to_dict()).save()
    log = activity.ActivityLog()
    target = Target("thread", "t1", "Chat", provider="codex")
    for idx in range(6):
        log.record(target, "manual", "prompt", "accepted", f"d-{idx}")
    rows = log.read()
    assert [row["detail"] for row in rows] == ["d-3", "d-4", "d-5"]


def test_inspect_storage_empty_and_populated(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    summary_empty = inspect_storage(empty)
    assert summary_empty.db_bytes == 0 and summary_empty.activity == 0
    assert not (empty / "recharge.sqlite").exists()

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    _seed_storage(cfg)
    summary = inspect_storage(cfg)
    assert summary.db_bytes > 0
    assert summary.activity == 5
    assert summary.attempts == 1
    assert summary.followups_active == 3
    assert summary.followups_completed == 2
    assert summary.followups_failed == 1
    assert summary.followups_uncertain == 1
    assert summary.tasks_active == 2
    assert summary.tasks_completed == 3
    assert summary.tasks_uncertain == 1
    assert summary.idempotency_uncertain == 1
    assert summary.quota_observations == 2
    assert summary.watch_state == 1
    assert summary.pings == 1
    assert summary.process_log_files == 4


def test_apply_retention_dry_run_and_safe_pruning(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    files = _seed_storage(cfg)
    policy = RetentionPolicy(activity_days=30, activity_max_rows=2, process_log_days=7, completed_queue_days=30, quota_history_days=90, prune_uncertain_deliveries=True)

    # Dry run reports exact counts without modifying DB or files.
    dry = apply_retention(policy, root=cfg, now=NOW, dry_run=True)
    assert dry.dry_run is True
    assert dry.activity_deleted == 3
    assert dry.completed_followups_deleted == 1
    assert dry.completed_tasks_deleted == 1
    assert dry.resolved_idempotency_deleted == 3
    assert dry.quota_observations_deleted == 1
    assert dry.process_logs_deleted == 3
    assert dry.preserved_uncertain_count == 3
    assert dry.preserved_failed_count == 1
    assert files["old_log"].exists()
    assert inspect_storage(cfg).activity == 5

    # Locked file is skipped even during real pruning; uncertain/failed/active/attempts stay intact.
    with open(files["locked_log"], "rb") as lock_stream:
        fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            real = apply_retention(policy, root=cfg, now=NOW, dry_run=False, vacuum=True)
        finally:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)

    assert real.dry_run is False
    assert real.activity_deleted == 3
    assert real.completed_followups_deleted == 1
    assert real.completed_tasks_deleted == 1
    assert real.resolved_idempotency_deleted == 3
    assert real.quota_observations_deleted == 1
    assert real.process_logs_deleted == 2
    assert real.preserved_uncertain_count == 3
    assert real.preserved_failed_count == 1

    assert not files["old_log"].exists()
    assert not files["old_status"].exists()
    assert files["recent_log"].exists()
    assert files["locked_log"].exists()
    assert files["outside"].exists()

    with closing(open_recharge_db(cfg / "recharge.sqlite")) as conn:
        assert [r[0] for r in conn.execute("SELECT title FROM activity ORDER BY id").fetchall()] == ["recent-2", "recent-3"]
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM custom_once").fetchone()[0] == 1
        assert {r[0] for r in conn.execute("SELECT id FROM followups").fetchall()} == {
            "f-rec-sent", "f-old-fail", "f-old-unc", "f-old-queued", "f-old-disp", "f-old-nat",
        }
        assert {r[0] for r in conn.execute("SELECT key FROM tasks").fetchall()} == {
            "k-null-launch", "k-rec-launch", "k-old-unc", "k-old-queued", "k-old-started",
        }
        assert {r[0] for r in conn.execute("SELECT idempotency_key FROM idempotency_keys").fetchall()} == {
            "id-old-unc", "id-old-res", "id-old-dis", "id-rec-acc",
        }
        assert conn.execute("SELECT COUNT(*) FROM quota_observations").fetchone()[0] == 1

    # Opting into prune_failed_tasks deletes old failed followups while still preserving uncertain rows.
    opt_in = apply_retention(RetentionPolicy(prune_failed_tasks=True), root=cfg, now=NOW)
    assert opt_in.completed_followups_deleted == 1
    assert opt_in.preserved_failed_count == 0
    assert opt_in.preserved_uncertain_count == 3


def test_apply_retention_can_skip_resolved_idempotency(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    _seed_storage(cfg)
    report = apply_retention(root=cfg, now=NOW, include_resolved_idempotency=False)
    assert report.resolved_idempotency_deleted == 0
    with closing(open_recharge_db(cfg / "recharge.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 7


def test_cli_storage_inspect_and_dry_run_prune(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    _seed_storage(cfg)

    assert cli.main(["storage", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["activity"] == 5

    assert cli.main(["storage", "--prune", "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True
    assert dry["preserved_uncertain_count"] == 3

    assert cli.main(["storage", "--prune"]) == 0
    assert "Pruned:" in capsys.readouterr().out


def test_app_entrypoint_routes_storage_and_diagnostics_to_cli(tmp_path: Path, monkeypatch, capsys) -> None:
    from recharge_ai_task import app

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))

    assert app.main(["storage", "--json"]) == 0
    storage_payload = json.loads(capsys.readouterr().out)
    assert "db_path" in storage_payload

    assert app.main(["diagnostics"]) == 0
    diag_payload = json.loads(capsys.readouterr().out)
    assert "app_version" in diag_payload
