"""Tests for Google Antigravity desktop and agy CLI quota, session, window, and watch support."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

import pytest

from recharge_ai_task import (
    antigravity,
    cli,
    google_ai,
    providers,
    queued_chats,
    quota,
    session_catalog,
    session_delivery,
    targets,
    watch,
    watch_state,
)
from recharge_ai_task.config import AppConfig, TERMINAL_PROVIDERS
from recharge_ai_task.new_chat import NewChatRequest
from recharge_ai_task.targets import Target


SAMPLE_USAGE = {
    "conversation_id": "",
    "status": "SUCCESS",
    "response": "",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.82,
                            "reset_time": "2026-12-12T12:11:17Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.76,
                            "reset_time": "2026-12-05T17:11:17Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 1,
                            "reset_time": "1970-01-01T00:00:00Z",
                        },
                        {
                            "id": "3p-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 1,
                            "reset_time": "1970-01-01T00:00:00Z",
                        },
                    ],
                },
            ]
        },
    },
}


@contextmanager
def _sqlite(path: Path):
    with closing(sqlite3.connect(path)) as db:
        with db:
            yield db


@contextmanager
def _hold_presence_lock(monkeypatch, home: Path, conversation_id: str):
    lock_path = Path(home) / "presence" / f"{conversation_id}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch()
    if sys.platform == "win32":
        orig = antigravity.is_presence_locked
        target_home = Path(home).resolve()
        monkeypatch.setattr(
            antigravity,
            "is_presence_locked",
            lambda h, cid: (Path(h).resolve() == target_home and cid == conversation_id) or orig(h, cid),
        )
        try:
            yield
        finally:
            monkeypatch.setattr(antigravity, "is_presence_locked", orig)
        return
    import fcntl
    lock_fd = os.open(lock_path, os.O_RDWR)
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _make_agy_home(tmp_path: Path, *, cid: str | None = None, cwd: Path | None = None,
                   title: str = "Refactor auth", preview: str = "First prompt",
                   status: str = "CASCADE_RUN_STATUS_IDLE", parent_id: str = "",
                   archived: int = 0, project: str = "MyApp") -> tuple[Path, str, Path]:
    home = tmp_path / "antigravity-cli"
    (home / "conversations").mkdir(parents=True, exist_ok=True)
    cid = cid or str(uuid.uuid4())
    cwd = cwd or (tmp_path / "workspace")
    cwd.mkdir(parents=True, exist_ok=True)
    db_file = home / "conversations" / f"{cid}.db"
    db_file.write_bytes(b"sqlite-fixture")
    summary_db = home / "conversation_summaries.db"
    with _sqlite(summary_db) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                preview TEXT NOT NULL DEFAULT '',
                last_modified_time TEXT NOT NULL DEFAULT '',
                workspace_uris TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT '',
                parent_conversation_id TEXT NOT NULL DEFAULT '',
                killed INTEGER NOT NULL DEFAULT 0
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS conversations_fts (
                conversation_id TEXT,
                chunk_index INTEGER,
                project TEXT,
                archived INTEGER
            )"""
        )
        db.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?)",
            (
                cid,
                title,
                preview,
                "2026-12-05 18:58:17.017855326+00:00",
                json.dumps([cwd.as_uri()]),
                status,
                parent_id,
                0,
            ),
        )
        db.execute(
            "INSERT INTO conversations_fts VALUES (?,?,?,?)",
            (cid, -1, project, archived),
        )
    return home, cid, cwd


def test_parse_antigravity_usage_orders_windows_and_handles_unstarted():
    parsed = antigravity.parse_antigravity_usage(SAMPLE_USAGE)
    assert parsed.plan_type == "Antigravity"
    assert not parsed.rate_limit_reached
    assert parsed.primary.label == "Gemini 5-hour"
    assert parsed.primary.window_duration_mins == 300
    assert parsed.primary.used_percent == 24.0
    assert parsed.primary.resets_at > 0
    assert parsed.secondary.label == "Gemini Weekly"
    assert parsed.secondary.window_duration_mins == 10080
    assert parsed.secondary.used_percent == 18.0
    assert [w.label for w in parsed.additional] == ["Claude/GPT 5-hour", "Claude/GPT Weekly"]
    assert all(w.used_percent == 0.0 and w.resets_at == 0 for w in parsed.additional)
    formatted = quota.format_quota(parsed)
    assert formatted.startswith("Antigravity Quota\n")
    assert "Codex Quota" not in formatted
    assert "Gemini 5-hour: 76% left" in formatted


def test_parse_antigravity_usage_handles_disabled_bucket_without_reset_time():
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.887, "reset_time": "2026-12-13T12:10:27Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.57, "reset_time": "2026-12-06T17:10:27Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0, "reset_time": "2026-12-12T20:08:48Z"},
                            {"id": "3p-5h", "window": "5h", "disabled": True, "remaining_fraction": 0},
                        ],
                    },
                ]
            },
        },
    }
    parsed = antigravity.parse_antigravity_usage(payload)
    assert [w.label for w in quota.quota_windows(parsed)] == [
        "Gemini 5-hour",
        "Gemini Weekly",
        "Claude/GPT 5-hour",
        "Claude/GPT Weekly",
    ]
    assert parsed.primary.used_percent == 43.0
    assert parsed.secondary.used_percent == 11.3
    assert parsed.additional[0].label == "Claude/GPT 5-hour"
    assert parsed.additional[0].disabled is True
    assert parsed.additional[1].label == "Claude/GPT Weekly"
    assert parsed.additional[1].used_percent == 100.0
    assert parsed.additional[1].resets_at > 0
    # Only Claude/GPT is exhausted while Gemini still has capacity: provider is NOT blocked.
    assert not parsed.rate_limit_reached
    assert not quota.quota_blocked(parsed)
    assert quota.quota_partially_exhausted(parsed) == ["Claude/GPT"]
    # Snapshot round-trip preserves independent group and disabled metadata.
    restored = quota.quota_from_snapshot(quota.quota_to_snapshot(parsed))
    assert restored == parsed
    assert not quota.quota_blocked(restored)
    assert quota.quota_partially_exhausted(restored) == ["Claude/GPT"]
    # CLI formatting shows Claude/GPT 5-hour disabled and does not report the whole provider blocked.
    formatted = quota.format_quota(parsed)
    assert "Claude/GPT 5-hour: disabled (weekly limit reached)" in formatted
    assert "Blocked:" not in formatted
    assert "Partially exhausted (Claude/GPT)" in formatted
    # Unrelated Claude/GPT weekly exhaustion must not delay a Gemini or unnamed banner.
    assert antigravity.matching_reset_at(parsed, "Usage limit reached for gemini-pro. Resets in 30m.") is None
    assert antigravity.matching_reset_at(parsed, "Usage limit reached. Resets in 30m.") is None
    assert antigravity.matching_reset_at(parsed, "Usage limit reached for claude-opus. Resets in 30m.") == parsed.additional[1].resets_at

    # All buckets disabled must still fail visibly rather than assume availability.
    all_disabled = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {"groups": [{"name": "Claude and GPT models", "buckets": [{"window": "5h", "disabled": True, "remaining_fraction": 0}]}]},
        },
    }
    with pytest.raises(RuntimeError, match="no active quota windows"):
        antigravity.parse_antigravity_usage(all_disabled)


def test_parse_antigravity_usage_never_falsely_rounds_tiny_remainder_to_exhausted():
    payload = json.loads(json.dumps(SAMPLE_USAGE))
    payload["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.0004
    parsed = antigravity.parse_antigravity_usage(payload)
    assert parsed.primary.used_percent == 99.9
    assert not parsed.rate_limit_reached
    assert not quota.quota_blocked(parsed)

    # Exhausting only Gemini while Claude/GPT still has capacity is partial exhaustion, not blocked.
    payload["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.0
    only_gemini = antigravity.parse_antigravity_usage(payload)
    assert only_gemini.primary.used_percent == 100.0
    assert not only_gemini.rate_limit_reached
    assert not quota.quota_blocked(only_gemini)
    assert quota.quota_partially_exhausted(only_gemini) == ["Gemini"]

    # Exhausting BOTH Gemini and Claude/GPT marks Antigravity fully exhausted/blocked.
    payload["command"]["data"]["groups"][1]["buckets"][0]["remaining_fraction"] = 0.0
    payload["command"]["data"]["groups"][1]["buckets"][0]["reset_time"] = "2026-12-12T20:08:48Z"
    both_exhausted = antigravity.parse_antigravity_usage(payload)
    assert both_exhausted.rate_limit_reached
    assert quota.quota_blocked(both_exhausted)
    assert quota.quota_partially_exhausted(both_exhausted) == []
    # Next recovery reset is the earliest group to recover (Gemini 5-hour), not the slower 7-day reset.
    assert quota.next_recovery_reset_at(both_exhausted) == both_exhausted.primary.resets_at
    assert "Blocked:" in quota.format_quota(both_exhausted)


@pytest.mark.parametrize("bad", [
    "not a dict",
    {"status": "ERROR", "error": "not signed in"},
    {"status": "SUCCESS", "command": {"name": "other", "data": {}}},
    {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}},
    {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"name": "G", "buckets": [{"window": "5h", "remaining_fraction": 1.5, "reset_time": "2026-12-05T17:11:17Z"}]}]}}},
    {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"name": "G", "buckets": [{"window": "5h", "remaining_fraction": 0.5, "reset_time": "1970-01-01T00:00:00Z"}]}]}}},
])
def test_parse_antigravity_usage_rejects_malformed_or_failed_payloads(bad):
    with pytest.raises(RuntimeError):
        antigravity.parse_antigravity_usage(bad)


def test_fetch_antigravity_quota_cli_and_quota_command(tmp_path, capsys):
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\nimport json, sys\nassert sys.argv[1:] == ['usage', '--json']\nprint(json.dumps({SAMPLE_USAGE!r}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    assert "antigravity" not in TERMINAL_PROVIDERS
    result = antigravity.fetch_antigravity_quota(str(fake_agy))
    assert result.primary.label == "Gemini 5-hour"
    assert cli.main(["quota", "--provider", "antigravity", "--antigravity", str(fake_agy)]) == 0
    out = capsys.readouterr().out
    assert "Antigravity Quota" in out and "Gemini 5-hour: 76% left" in out


def test_antigravity_noninteractive_subcommands_rejected_for_wrapper():
    for subcommand in ("usage", "conversations", "models", "acp", "update"):
        with pytest.raises(ValueError, match="local interactive terminal"):
            google_ai.validate_interactive_args("antigravity", [subcommand])
    google_ai.validate_interactive_args("antigravity", ["--conversation", str(uuid.uuid4())])
    google_ai.validate_interactive_args("antigravity", ["-i=continue work"])


def test_antigravity_session_discovery_filters_subagents_archived_and_symlinks(tmp_path, monkeypatch):
    home, main_id, cwd = _make_agy_home(tmp_path, title="Main chat", status="CASCADE_RUN_STATUS_RUNNING")
    sub_id = str(uuid.uuid4())
    arch_id = str(uuid.uuid4())
    _make_agy_home(tmp_path, cid=sub_id, cwd=cwd, title="Subagent", parent_id=main_id)
    _make_agy_home(tmp_path, cid=arch_id, cwd=cwd, title="Archived", archived=1)
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))

    inventory = session_catalog.discover_sessions("antigravity")
    assert not inventory.warnings
    assert len(inventory.targets) == 1
    target = inventory.targets[0]
    assert target.provider == "antigravity"
    assert target.kind == "session"
    assert target.id == main_id
    assert target.title == "Main chat"
    assert target.cwd == str(cwd)
    assert target.task_status == "Running"
    assert target.project_name == "MyApp"
    assert target.last_active_at is not None and target.last_active_at > 1_700_000_000
    assert session_catalog.validate_session(target).id == main_id
    assert session_catalog.quota_profile_matches(target)

    # Profile mismatch must block automatic recovery.
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(tmp_path / "other-profile"))
    assert not session_catalog.quota_profile_matches(target)

    # Symlink escape must fail validation.
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"x")
    link = home / "conversations" / f"{main_id}-link.db"
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        session_catalog.validate_session(replace(target, endpoint=str(link)))


def test_antigravity_idle_parent_stays_running_while_live_descendant_works(tmp_path, monkeypatch):
    home, main_id, cwd = _make_agy_home(tmp_path, title="Parent", status="CASCADE_RUN_STATUS_IDLE")
    child_id = str(uuid.uuid4())
    _make_agy_home(tmp_path, cid=child_id, cwd=cwd, title="Worker", status="CASCADE_RUN_STATUS_RUNNING",
                   parent_id=main_id)
    finished_id = str(uuid.uuid4())
    _make_agy_home(tmp_path, cid=finished_id, cwd=cwd, title="Finished worker",
                   status="CASCADE_RUN_STATUS_IDLE", parent_id=main_id)
    archived_id = str(uuid.uuid4())
    _make_agy_home(tmp_path, cid=archived_id, cwd=cwd, title="Archived worker",
                   status="CASCADE_RUN_STATUS_RUNNING", parent_id=main_id, archived=1)
    _make_steps_db(home / "conversations" / f"{main_id}.db", [])
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))

    target = next(item for item in session_catalog.discover_sessions("antigravity").targets
                  if item.id == main_id)
    assert target.task_status == "Running"
    assert target.goal_status == "No goal"

    # A specific-session lookup still reads child lifecycle rows from the same profile.
    scoped = session_catalog._read_antigravity_sessions(home, conversation_id=main_id)
    assert len(scoped) == 1 and scoped[0].task_status == "Running"


def test_antigravity_running_parent_aggregation_ignores_killed_and_cyclic_rows():
    root = str(uuid.uuid4())
    worker = str(uuid.uuid4())
    killed = str(uuid.uuid4())
    a = str(uuid.uuid4())
    b = str(uuid.uuid4())
    rows = [
        {"conversation_id": root, "parent_conversation_id": "", "status": "CASCADE_RUN_STATUS_IDLE"},
        {"conversation_id": worker, "parent_conversation_id": root, "status": "CASCADE_RUN_STATUS_RUNNING"},
        {"conversation_id": killed, "parent_conversation_id": root, "status": "CASCADE_RUN_STATUS_RUNNING", "killed": 1},
        {"conversation_id": a, "parent_conversation_id": b, "status": "CASCADE_RUN_STATUS_RUNNING"},
        {"conversation_id": b, "parent_conversation_id": a, "status": "CASCADE_RUN_STATUS_IDLE"},
    ]

    assert session_catalog._antigravity_running_parents(rows) == {root}
    assert session_catalog._antigravity_running_parents(rows, {worker}) == set()


def test_antigravity_running_parent_aggregation_follows_nested_active_descendant():
    root = str(uuid.uuid4())
    child = str(uuid.uuid4())
    grandchild = str(uuid.uuid4())
    rows = [
        {"conversation_id": root, "parent_conversation_id": "", "status": "CASCADE_RUN_STATUS_IDLE"},
        {"conversation_id": child, "parent_conversation_id": root, "status": "CASCADE_RUN_STATUS_IDLE"},
        {"conversation_id": grandchild, "parent_conversation_id": child, "status": "CASCADE_RUN_STATUS_RUNNING"},
    ]

    assert session_catalog._antigravity_running_parents(rows) == {root, child}


def test_antigravity_finished_and_archived_children_do_not_keep_parent_running(tmp_path, monkeypatch):
    home, main_id, cwd = _make_agy_home(tmp_path, title="Idle parent", status="CASCADE_RUN_STATUS_IDLE")
    _make_agy_home(tmp_path, cid=str(uuid.uuid4()), cwd=cwd, title="Finished child",
                   status="CASCADE_RUN_STATUS_IDLE", parent_id=main_id)
    _make_agy_home(tmp_path, cid=str(uuid.uuid4()), cwd=cwd, title="Archived child",
                   status="CASCADE_RUN_STATUS_RUNNING", parent_id=main_id, archived=1)
    _make_steps_db(home / "conversations" / f"{main_id}.db", [])
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))

    target = next(item for item in session_catalog.discover_sessions("antigravity").targets
                  if item.id == main_id)
    assert target.task_status == "Idle"
    assert target.goal_status == "No goal"


def test_antigravity_running_child_does_not_replace_protected_parent_state(tmp_path, monkeypatch):
    home, parent_id, cwd = _make_agy_home(tmp_path, title="Cancelling parent",
                                          status="CASCADE_RUN_STATUS_CANCELLING")
    _make_agy_home(tmp_path, cid=str(uuid.uuid4()), cwd=cwd, title="Active child",
                   status="CASCADE_RUN_STATUS_RUNNING", parent_id=parent_id)
    _make_steps_db(home / "conversations" / f"{parent_id}.db", [])
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))

    target = session_catalog.discover_sessions("antigravity").targets[0]
    assert target.task_status == "Stopping"
    assert target.goal_status == "No goal"


def test_antigravity_session_command_and_stream_json_acceptance(tmp_path, monkeypatch):
    home, cid, cwd = _make_agy_home(tmp_path, title="Resume target")
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    target = session_catalog.discover_sessions("antigravity").targets[0]

    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        f"assert args[:4] == ['--conversation', {cid!r}, '--output-format', 'stream-json'], args\n"
        "assert args[4] == '--print=Continue work', args\n"
        f"print(json.dumps({{'event': 'init', 'conversation_id': {cid!r}}}), flush=True)\n"
        f"print(json.dumps({{'event': 'step_update', 'step_update': {{'conversation_id': {cid!r}, 'step_index': 2, 'state': 'DONE', 'step_type': 'user_input'}}}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    AppConfig(antigravity_path=str(fake_agy)).save()
    monkeypatch.setattr(session_delivery, "active_session", lambda _target: False)

    open_args, _ = session_delivery.session_command(target)
    assert open_args == [str(fake_agy), "--conversation", cid]
    send_args, _ = session_delivery.session_command(target, message="Continue work")
    assert send_args == [str(fake_agy), "--conversation", cid, "--output-format", "stream-json", "--print=Continue work"]

    detail = session_delivery.continue_session(target, "Continue work", timeout=5)
    assert cid in detail


def test_antigravity_discover_targets_combines_windows_and_cli_sessions(tmp_path, monkeypatch):
    home, cid, _cwd = _make_agy_home(tmp_path, title="CLI chat")
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    window = Target("window", "12345", "Antigravity", instance=":0:999", pid=999, provider="antigravity")
    monkeypatch.setattr(targets, "discover_windows", lambda provider="codex", **kw: [window] if provider == "antigravity" else [])

    inventory = targets.discover_targets("antigravity")
    assert {t.kind for t in inventory.targets} == {"window", "session"}
    assert {t.id for t in inventory.targets} == {"12345", cid}


def test_antigravity_installed_detection_supports_desktop_home_and_window(tmp_path, monkeypatch):
    from recharge_ai_task import claude, muse, opencode

    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(tmp_path / "no-cli"))
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(tmp_path / "app"))
    (tmp_path / "app").mkdir()
    monkeypatch.setattr(providers, "codex_home", lambda: tmp_path / "codex")
    monkeypatch.setattr(claude, "claude_home", lambda: tmp_path / "claude")
    monkeypatch.setattr(session_catalog, "muse_home", lambda: tmp_path / "muse")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    def missing(*_):
        raise FileNotFoundError("missing")

    for module, attr in ((quota, "discover_codex"), (claude, "discover_claude"),
                         (muse, "discover_muse"), (opencode, "discover_opencode"),
                         (google_ai, "discover_google_cli")):
        monkeypatch.setattr(module, attr, missing)
    monkeypatch.setattr(providers, "discover_windows", lambda *_: [])

    assert providers.installed_providers() == {"antigravity": None}


def test_antigravity_watch_and_queued_chat_use_antigravity_quota(tmp_path, monkeypatch):
    home, cid, cwd = _make_agy_home(tmp_path, title="Watched chat")
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    target = replace(session_catalog.discover_sessions("antigravity").targets[0], send_prompt=True, send_goal=False)

    now = int(time.time())
    blocked = quota.Quota("Antigravity", quota.RateWindow(100.0, 300, now + 60, "Gemini 5-hour"), None, True)
    available = quota.Quota("Antigravity", quota.RateWindow(20.0, 300, now + 60, "Gemini 5-hour"), None, False)
    snapshots = iter([blocked, available, available])
    monkeypatch.setattr(antigravity, "fetch_antigravity_quota", lambda *_a, **_kw: next(snapshots))
    sent = []
    monkeypatch.setattr(watch, "send_signals", lambda targets_arg, msg, **kw: sent.append((targets_arg[0].id, msg)) or [watch.DeliveryResult(targets_arg[0], True, "accepted")])

    class StopAfterDelivery(watch.StopEvent):
        def wait(self, seconds):
            if sent:
                self.set()
            return self.is_set()

    state = watch.WatchState()
    cfg = watch.WatchConfig(provider="antigravity", desktop_targets=(target,), grace_seconds=0, poll_seconds=1, state=state)
    assert watch.run_desktop_watch(cfg, StopAfterDelivery()) == 0
    assert sent == [(cid, cfg.continue_prompt)]

    # Watch state path scopes to Antigravity profile independently of binary path.
    config = AppConfig(desktop_targets=[target.to_dict()], antigravity_path="/bin/agy")
    p1 = watch_state.state_path(config)
    config.antigravity_path = "/opt/agy"
    assert watch_state.state_path(config) == p1
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(tmp_path / "other-agy"))
    assert watch_state.state_path(config) != p1
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))

    # Queued Antigravity new chat records profile and is not blocked as terminal-only.
    queued = queued_chats.queue_chat(NewChatRequest("antigravity", str(cwd), "Start task")).target
    assert queued.instance == str(home)
    assert "verified quota unavailable" not in queued_chats.hydrate(queued).status


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field_no: int, data: bytes) -> bytes:
    return _pb_varint((field_no << 3) | 2) + _pb_varint(len(data)) + data


def _make_steps_db(path: Path, steps: list[tuple[int, int, bytes]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with _sqlite(path) as db:
        db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
        db.executemany("INSERT INTO steps VALUES (?,?,?)", steps)


@pytest.mark.parametrize("error, expected", [
    (b"RESOURCE_EXHAUSTED (code 429): quota reached", "Stopped by quota"),
    (b"Provider connection failed", "Error"),
])
def test_antigravity_idle_terminal_error_is_projected_without_a_goal(tmp_path, monkeypatch, error, expected):
    home, cid, _ = _make_agy_home(tmp_path)
    db_file = home / "conversations" / f"{cid}.db"
    _make_steps_db(db_file, [(0, 14, b"input"), (1, 17, error)])
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    target = session_catalog.discover_sessions("antigravity").targets[0]
    assert (target.task_status, target.goal_status) == (expected, "No goal")
    assert session_catalog.validate_session(target).task_status == expected


@pytest.mark.parametrize("error, expected", [
    (b"RESOURCE_EXHAUSTED (code 429)", "Stopped by quota"),
    (b"Individual quota reached", "Stopped by quota"),
    (b"Rate limit exceeded", "Stopped by quota"),
    (b'{"error":{"code":429}}', "Stopped by quota"),
    (b"HTTP 429 Too Many Requests", "Stopped by quota"),
    (b"Failed to load quota settings", "Error"),
    (b"Task 429 failed", "Error"),
    (b"Quota is available, but network connection failed", "Error"),
])
def test_antigravity_terminal_error_requires_specific_quota_evidence(tmp_path, error, expected):
    db_file = tmp_path / "conversation.db"
    _make_steps_db(db_file, [(0, 17, error)])
    assert antigravity.read_terminal_status(db_file) == expected


def test_antigravity_new_parent_work_supersedes_terminal_error(tmp_path, monkeypatch):
    home, cid, _ = _make_agy_home(tmp_path)
    db_file = home / "conversations" / f"{cid}.db"
    _make_steps_db(db_file, [(0, 17, b"quota reached"), (1, 14, b"new input")])
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    assert session_catalog.discover_sessions("antigravity").targets[0].task_status == "Idle"
    with _sqlite(home / "conversation_summaries.db") as db:
        db.execute("UPDATE conversation_summaries SET status = ? WHERE conversation_id = ?",
                   ("CASCADE_RUN_STATUS_RUNNING", cid))
    _make_steps_db(db_file, [(0, 17, b"quota reached")])
    assert session_catalog.discover_sessions("antigravity").targets[0].task_status == "Running"


@pytest.mark.parametrize("child_time, expected", [
    ("2026-12-27 03:12:10+00:00", "Running"),
    ("2026-12-27 03:12:31+00:00", "Running"),
    ("", "Running"),
])
def test_antigravity_terminal_error_keeps_running_child_despite_timestamp(tmp_path, monkeypatch, child_time, expected):
    home, cid, cwd = _make_agy_home(tmp_path)
    _make_agy_home(tmp_path, cid=str(uuid.uuid4()), cwd=cwd,
                   status="CASCADE_RUN_STATUS_RUNNING", parent_id=cid)
    with _sqlite(home / "conversation_summaries.db") as db:
        db.execute("UPDATE conversation_summaries SET last_modified_time = ? WHERE parent_conversation_id = ?",
                   (child_time, cid))
    db_file = home / "conversations" / f"{cid}.db"
    _make_steps_db(db_file, [(0, 17, b"quota reached")])
    # Native metadata field 1 holds the step creation timestamp.
    seconds = 1798341150  # 2026-12-27 03:12:30 UTC
    metadata = _pb_bytes(1, _pb_varint(8) + _pb_varint(seconds))
    with _sqlite(db_file) as db:
        db.execute("ALTER TABLE steps ADD COLUMN metadata BLOB")
        db.execute("UPDATE steps SET metadata = ?", (metadata,))
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    target = session_catalog.discover_sessions("antigravity").targets[0]
    assert (target.task_status, target.goal_status) == (expected, "No goal")


def test_antigravity_desktop_and_cli_discovery_titles_projects_and_last_active(tmp_path, monkeypatch):
    from recharge_ai_task import projects

    cli_home = tmp_path / "antigravity-cli"
    app_home = tmp_path / "antigravity"
    cfg_home = tmp_path / "config"
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(cli_home))
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(app_home))
    monkeypatch.setenv("ANTIGRAVITY_CONFIG_HOME", str(cfg_home))

    # Native projects (gitFolder, folderUri, default-cli-project, and an internal sidecar to ignore).
    proj_dir = cfg_home / "projects"
    proj_dir.mkdir(parents=True)
    repo_a = tmp_path / "overhype"
    repo_a.mkdir()
    parent_dir = tmp_path / "linux"
    child_repo = parent_dir / "Tiny4Linux"
    (child_repo / ".git").mkdir(parents=True)
    (proj_dir / "proj-overhype.json").write_text(json.dumps({
        "id": "proj-overhype",
        "name": "Overhype Custom Name",
        "projectResources": {"resources": [{"gitFolder": {"folderUri": repo_a.as_uri()}}]},
    }), encoding="utf-8")
    (proj_dir / "default-cli-project.json").write_text(json.dumps({
        "id": "default-cli-project",
        "name": "CLI Project",
        "projectResources": {},
    }), encoding="utf-8")
    (proj_dir / "sidecar.json").write_text(json.dumps({
        "id": "sidecar-1",
        "name": "swarm/swarm_board",
        "sidecar": {"sidecarId": "swarm/swarm_board"},
    }), encoding="utf-8")

    # CLI store: one chat with ancestor+child URIs, one workspace-less chat with custom annotation title.
    cid_cli = str(uuid.uuid4())
    cid_noworkspace = str(uuid.uuid4())
    (cli_home / "conversations").mkdir(parents=True)
    (cli_home / "annotations").mkdir(parents=True)
    _make_steps_db(cli_home / "conversations" / f"{cid_cli}.db", [])
    _make_steps_db(cli_home / "conversations" / f"{cid_noworkspace}.db", [])
    # Make workspace-less db mtime much newer than last_modified_time to verify mtime pickup.
    newer_ts = 1796590000.0
    os.utime(cli_home / "conversations" / f"{cid_noworkspace}.db", (newer_ts, newer_ts))
    (cli_home / "annotations" / f"{cid_noworkspace}.pbtxt").write_text('title:"Test T\\303\\265\\303\\244 Chat"', encoding="utf-8")

    with _sqlite(cli_home / "conversation_summaries.db") as db:
        db.execute("""CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT,
            last_user_input_time TEXT, workspace_uris TEXT, status TEXT, project_id TEXT,
            source TEXT, parent_conversation_id TEXT, killed INTEGER)""")
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            cid_cli, "", "Continue work", "2026-12-06 17:16:21.217485694+00:00", "",
            json.dumps([parent_dir.as_uri(), child_repo.as_uri()]), "CASCADE_RUN_STATUS_IDLE",
            "default-cli-project", "", "", 0,
        ))
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            cid_noworkspace, "", "test", "2026-12-05 18:57:03.32497+00:00", "",
            "", "CASCADE_RUN_STATUS_IDLE", "default-cli-project", "", "", 0,
        ))

    # Desktop store: one active desktop chat (locked in presence/) + mirrored CLI row (no local .db) + archived annotation.
    cid_desk = str(uuid.uuid4())
    cid_arch = str(uuid.uuid4())
    (app_home / "conversations").mkdir(parents=True)
    (app_home / "annotations").mkdir(parents=True)
    (app_home / "presence").mkdir(parents=True)
    _make_steps_db(app_home / "conversations" / f"{cid_desk}.db", [])
    _make_steps_db(app_home / "conversations" / f"{cid_arch}.db", [])
    (app_home / "annotations" / f"{cid_desk}.pbtxt").write_text('title:"Antigravity Full Desktop Title"', encoding="utf-8")
    (app_home / "annotations" / f"{cid_arch}.pbtxt").write_text('title:"Archived"\narchived: true\n', encoding="utf-8")
    with _sqlite(app_home / "conversation_summaries.db") as db:
        db.execute("""CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT,
            last_user_input_time TEXT, workspace_uris TEXT, status TEXT, project_id TEXT,
            source TEXT, parent_conversation_id TEXT, killed INTEGER)""")
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            cid_desk, "Old Auto Title", "Old Auto Title", "2026-12-06 12:55:33.271162125+00:00", "",
            json.dumps([repo_a.as_uri()]), "CASCADE_RUN_STATUS_RUNNING", "proj-overhype", "", "", 0,
        ))
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            cid_arch, "Archived", "Archived", "2026-12-06 12:00:00+00:00", "",
            json.dumps([repo_a.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "proj-overhype", "", "", 0,
        ))
        # Mirrored CLI row in Desktop DB must not create a duplicate.
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            cid_cli, "", "Continue work", "2026-12-06 17:16:21+00:00", "",
            json.dumps([parent_dir.as_uri(), child_repo.as_uri()]), "CASCADE_RUN_STATUS_IDLE",
            "default-cli-project", "CORTEX_TRAJECTORY_SOURCE_CLI", "", 0,
        ))

    with _hold_presence_lock(monkeypatch, app_home, cid_desk):
        window = Target("window", "999", "Antigravity Full Desk...", instance=":1:42", pid=42, provider="antigravity")
        monkeypatch.setattr(targets, "discover_windows", lambda provider="codex", **kw: [window] if provider == "antigravity" else [])
        inventory = targets.discover_targets("antigravity")

    by_id = {t.id: t for t in inventory.targets}
    assert set(by_id) == {"999", cid_cli, cid_noworkspace, cid_desk}
    # Child git repo wins over parent folder ("Tiny4Linux", not "linux").
    assert by_id[cid_cli].project_name == "Tiny4Linux"
    assert by_id[cid_cli].cwd == str(child_repo)
    # Workspace-less chat is retained with UTF-8 unescaped annotation title, CLI Project name, and newer db mtime.
    assert by_id[cid_noworkspace].title == "Test Tõä Chat"
    assert by_id[cid_noworkspace].project_name == "CLI Project"
    assert by_id[cid_noworkspace].last_active_at == pytest.approx(newer_ts, abs=1.0)
    # Desktop chat uses annotation title, native project name, active status, and real goal status.
    assert by_id[cid_desk].title == "Antigravity Full Desktop Title"
    assert by_id[cid_desk].project_name == "Overhype Custom Name"
    assert by_id[cid_desk].status == "Open in Antigravity Desktop"
    assert by_id[cid_desk].goal_status == "No goal"
    assert session_catalog.quota_profile_matches(by_id[cid_desk])
    # Ellipsized Desktop window is enriched with full title, project, and last_active_at.
    assert by_id["999"].title == "Antigravity Full Desktop Title"
    assert by_id["999"].project_name == "Overhype Custom Name"
    assert by_id["999"].last_active_at == by_id[cid_desk].last_active_at

    # Native projects list excludes internal sidecars and includes both native and target workspaces.
    catalog = projects.load_projects("antigravity", targets=inventory.targets)
    names = {p.name for p in catalog.projects}
    assert {"Overhype Custom Name", "Tiny4Linux"} <= names
    assert "swarm/swarm_board" not in names

    # Creating a native Antigravity project writes ~/.gemini/config/projects/<id>.json idempotently.
    new_dir = tmp_path / "brand-new-proj"
    req = projects.ProjectRequest("antigravity", "Brand New Project", str(new_dir), create_folder=True)
    created = projects.create_project(req)
    assert created == projects.create_project(req)
    assert new_dir.is_dir()
    assert (proj_dir / f"{created.id}.json").is_file()
    reloaded = projects.load_projects("antigravity")
    assert any(p.id == created.id and p.name == "Brand New Project" for p in reloaded.projects)


def test_antigravity_goal_status_detection_avoids_false_positives_and_tracks_lifecycle(tmp_path):
    # Tool output (step_type=132) or background task notification (step_type=101 starting with [Message])
    # mentioning `/goal` or `GOAL_COMPLETE` must NOT falsely mark a chat as having a goal.
    non_goal_db = tmp_path / "non_goal.db"
    _make_steps_db(non_goal_db, [
        (0, 14, _pb_bytes(1, _pb_bytes(2, b"Check /goal support in code"))),
        (1, 132, b"grep output: The user has marked this task with /goal <!-- GOAL_COMPLETE -->"),
        (2, 101, _pb_bytes(1, _pb_bytes(1, b"[Message] timestamp=2026-12-07 Task finished: The user has marked this task with /goal"))),
        (3, 15, _pb_bytes(1, b"Explaining <!-- GOAL_COMPLETE -->")),
    ])
    assert antigravity.read_goal_status(non_goal_db, "CASCADE_RUN_STATUS_RUNNING") == "No goal"

    # Real /goal active while running, paused when idle, stopped by quota on 429, complete on marker, cancelled -> No goal.
    goal_db = tmp_path / "goal.db"
    start_step = (0, 14, _pb_bytes(1, _pb_bytes(2, b"/goal Finish overnight migration")))
    _make_steps_db(goal_db, [start_step])
    assert antigravity.read_goal_status(goal_db, "CASCADE_RUN_STATUS_RUNNING") == "Active"
    assert antigravity.read_goal_status(goal_db, "CASCADE_RUN_STATUS_IDLE") == "Paused"

    quota_db = tmp_path / "quota_goal.db"
    _make_steps_db(quota_db, [start_step, (1, 17, b"RESOURCE_EXHAUSTED (code 429): quota reached")])
    assert antigravity.read_goal_status(quota_db, "CASCADE_RUN_STATUS_IDLE") == "Stopped by quota"

    complete_db = tmp_path / "complete_goal.db"
    _make_steps_db(complete_db, [start_step, (1, 15, b"All done\n<!-- GOAL_COMPLETE -->")])
    assert antigravity.read_goal_status(complete_db, "CASCADE_RUN_STATUS_IDLE") == "Complete"

    cancelled_db = tmp_path / "cancelled_goal.db"
    _make_steps_db(cancelled_db, [start_step, (1, 15, b"Stopping\n<!-- GOAL_CANCELLED -->")])
    assert antigravity.read_goal_status(cancelled_db, "CASCADE_RUN_STATUS_IDLE") == "No goal"


def test_antigravity_active_session_allows_interactive_agy_and_blocks_only_same_headless_print(tmp_path, monkeypatch):
    from types import SimpleNamespace

    home, cid, cwd = _make_agy_home(tmp_path, title="Live CLI chat")
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    target = session_catalog.discover_sessions("antigravity").targets[0]

    def fake_procs(procs):
        monkeypatch.setattr(session_delivery.psutil, "Process", lambda: SimpleNamespace(username=lambda: "user"))
        monkeypatch.setattr(session_delivery.psutil, "process_iter", lambda *_: procs)

    # Interactive `agy` in the same folder or even on the same conversation does NOT block delivery.
    interactive_same_dir = SimpleNamespace(info={"name": "agy"}, username=lambda: "user", cmdline=lambda: ["agy"], cwd=lambda: str(cwd))
    interactive_same_cid = SimpleNamespace(info={"name": "agy"}, username=lambda: "user", cmdline=lambda: ["agy", "--conversation", cid], cwd=lambda: str(cwd))
    headless_other_cid = SimpleNamespace(info={"name": "agy"}, username=lambda: "user", cmdline=lambda: ["agy", "--conversation", str(uuid.uuid4()), "--print=hi"], cwd=lambda: str(cwd))
    headless_same_cid = SimpleNamespace(info={"name": "agy"}, username=lambda: "user", cmdline=lambda: ["agy", "--conversation", cid, "--output-format", "stream-json", "--print=Continue"], cwd=lambda: str(cwd))

    fake_procs([interactive_same_dir, interactive_same_cid, headless_other_cid])
    assert session_delivery.active_session(target) is False

    fake_procs([headless_same_cid])
    assert session_delivery.active_session(target) is True


def test_antigravity_goal_recovery_and_unstarted_desktop_acp_delivery(tmp_path, monkeypatch):
    from recharge_ai_task import goal_control, recipient_readiness, target_delivery

    home, cid, cwd = _make_agy_home(tmp_path, title="Quota goal chat")
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    _make_steps_db(home / "conversations" / f"{cid}.db", [
        (0, 14, _pb_bytes(1, _pb_bytes(2, b"/goal Finish work"))),
        (1, 17, b"RESOURCE_EXHAUSTED (code 429): quota reached"),
    ])
    target = replace(session_catalog.discover_sessions("antigravity").targets[0], send_prompt=False, send_goal=True)
    assert target.goal_status == "Stopped by quota"
    assert target.signal_actions() == (False, True)

    # Startup quota-stopped scan includes quota-stopped Antigravity sessions.
    candidates, errors = goal_control.quota_stopped_targets([target])
    assert candidates == {target.key} and not errors

    sent = []
    real_continue = session_delivery.continue_session
    monkeypatch.setattr(session_delivery, "continue_session", lambda t, msg, **kw: sent.append((t.id, msg)) or f"Antigravity accepted {t.id}")
    res = target_delivery.recover_target(target, "", manual=False, send_prompt=False, require_goal=True)
    assert res.success and not res.skipped
    assert sent == [(cid, target_delivery.ANTIGRAVITY_GOAL_RESUME_PROMPT)]

    # Completed goal is skipped automatically and manually.
    _make_steps_db(home / "conversations" / f"{cid}.db", [
        (0, 14, _pb_bytes(1, _pb_bytes(2, b"/goal Finish work"))),
        (1, 15, b"Done\n<!-- GOAL_COMPLETE -->"),
    ])
    res_done = target_delivery.recover_target(target, "", manual=True, send_prompt=False, require_goal=True)
    assert res_done.success and res_done.skipped and res_done.terminal_state == "complete"
    monkeypatch.setattr(session_delivery, "continue_session", real_continue)

    # Automatic message on a completed goal skips cleanly; manual Send now still proceeds.
    completed_cli = replace(session_catalog.discover_sessions("antigravity").targets[0], send_prompt=True, send_goal=False)
    readiness_auto = recipient_readiness.recipient_readiness(completed_cli, AppConfig(), {}, "Continue", manual=False)
    assert readiness_auto.actions[0].state == "passive"
    msg_skip = target_delivery.deliver_targets([completed_cli], "Continue", manual=False)[0]
    assert msg_skip.success and msg_skip.skipped and msg_skip.terminal_state == "complete"

    # Unstarted Antigravity Desktop chat (no open Antigravity window) delivers BOTH messages and
    # Resume goal headlessly via `agy acp --gemini-dir=... --app-data-dir=antigravity --stdio`,
    # declining interactive permission requests without escalating privileges.
    app_home = tmp_path / "antigravity"
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(app_home))
    (app_home / "conversations").mkdir(parents=True)
    desk_id = str(uuid.uuid4())
    _make_steps_db(app_home / "conversations" / f"{desk_id}.db", [
        (0, 14, _pb_bytes(1, _pb_bytes(2, b"/goal Unstarted desktop goal"))),
        (1, 17, b"RESOURCE_EXHAUSTED (code 429): quota reached"),
    ])
    with _sqlite(app_home / "conversation_summaries.db") as db:
        db.execute("""CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT,
            workspace_uris TEXT, status TEXT, parent_conversation_id TEXT, killed INTEGER)""")
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?)", (
            desk_id, "Unstarted Desktop Chat", "Unstarted Desktop Chat", "2026-12-06 12:00:00+00:00",
            json.dumps([cwd.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "", 0,
        ))

    trace_path = tmp_path / "acp_trace.jsonl"
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"trace = open({str(trace_path)!r}, 'a', encoding='utf-8')\n"
        "trace.write(json.dumps({'argv': sys.argv[1:]}) + '\\n')\n"
        "trace.flush()\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    trace.write(json.dumps(msg) + '\\n')\n"
        "    trace.flush()\n"
        "    method = msg.get('method')\n"
        "    rid = msg.get('id')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': 1}}), flush=True)\n"
        "    elif method == 'session/resume':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': msg['params']['sessionId']}}), flush=True)\n"
        "    elif method == 'session/prompt':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_thought_chunk'}}}), flush=True)\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': 99, 'method': 'session/request_permission', 'params': {'options': [{'optionId': 'allow', 'kind': 'allow_once'}, {'optionId': 'deny', 'kind': 'reject_once'}]}}), flush=True)\n"
        "        perm_reply = json.loads(sys.stdin.readline())\n"
        "        trace.write(json.dumps({'perm_reply': perm_reply}) + '\\n')\n"
        "        trace.flush()\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}}), flush=True)\n"
        "    elif method == 'session/close':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    AppConfig(antigravity_path=str(fake_agy)).save()
    monkeypatch.setattr(targets, "discover_windows", lambda provider="codex", **kw: [])

    desk_target = [t for t in session_catalog.discover_sessions("antigravity").targets if t.id == desk_id][0]
    assert desk_target.status == "Saved Antigravity Desktop chat"
    assert desk_target.goal_status == "Stopped by quota"
    # Readiness reports Ready for BOTH Message and Resume goal even when Antigravity Desktop is unstarted.
    desk_both = replace(desk_target, send_prompt=True, send_goal=True)
    readiness_desk = recipient_readiness.recipient_readiness(desk_both, AppConfig(), {}, "Continue", manual=False)
    assert all(action.ready for action in readiness_desk.actions)

    # 1. Message delivery via headless ACP when Desktop is unstarted.
    msg_res = target_delivery.deliver_targets([desk_target], "Continue unstarted desktop", manual=False)[0]
    assert msg_res.success and "via ACP" in msg_res.detail
    proc = session_delivery._jobs.get(desk_target.key)
    if proc is not None:
        proc.wait(timeout=10)
    # Wait briefly for reader thread to release _jobs/claim.
    deadline = time.monotonic() + 5
    while desk_target.key in session_delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)

    # 2. Resume goal via headless ACP when Desktop is unstarted.
    goal_res = target_delivery.recover_target(desk_target, "", manual=False, send_prompt=False, require_goal=True)
    assert goal_res.success and not goal_res.skipped and "via ACP" in goal_res.detail
    proc = session_delivery._jobs.get(desk_target.key)
    if proc is not None:
        proc.wait(timeout=10)
    deadline = time.monotonic() + 5
    while desk_target.key in session_delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)

    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    argvs = [r["argv"] for r in records if "argv" in r]
    assert len(argvs) == 2
    for argv in argvs:
        assert argv[:3] == ["acp", f"--gemini-dir={app_home.resolve().parent}", f"--app-data-dir={app_home.resolve().name}"]
        assert "--stdio" in argv
        assert "--dangerously-skip-permissions" not in argv
    prompts = [r["params"]["prompt"][0]["text"] for r in records if r.get("method") == "session/prompt"]
    assert prompts == ["Continue unstarted desktop", target_delivery.ANTIGRAVITY_GOAL_RESUME_PROMPT]
    perm_replies = [r["perm_reply"] for r in records if "perm_reply" in r]
    assert len(perm_replies) == 2
    assert all(p["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"} for p in perm_replies)
    closes = [r for r in records if r.get("method") == "session/close"]
    assert len(closes) == 2


def test_antigravity_desktop_acp_errors_concurrency_and_active_tab_routing(tmp_path, monkeypatch):
    from recharge_ai_task import target_delivery

    app_home = tmp_path / "antigravity"
    cwd = tmp_path / "proj"
    cwd.mkdir()
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(app_home))
    (app_home / "conversations").mkdir(parents=True)
    (app_home / "presence").mkdir(parents=True)
    desk_id = str(uuid.uuid4())
    _make_steps_db(app_home / "conversations" / f"{desk_id}.db", [])
    with _sqlite(app_home / "conversation_summaries.db") as db:
        db.execute("""CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT,
            workspace_uris TEXT, status TEXT, parent_conversation_id TEXT, killed INTEGER)""")
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?)", (
            desk_id, "Desktop Routing Chat", "Desktop Routing Chat", "2026-12-06 12:00:00+00:00",
            json.dumps([cwd.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "", 0,
        ))

    # 1. ACP prompt error surfaces cleanly and does not report success.
    err_agy = tmp_path / "agy-err"
    err_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m, rid = msg.get('method'), msg.get('id')\n"
        "    if m in ('initialize', 'session/resume'):\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n"
        "    elif m == 'session/prompt':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32603, 'message': 'Model quota exceeded'}}), flush=True)\n",
        encoding="utf-8",
    )
    err_agy.chmod(0o755)
    AppConfig(antigravity_path=str(err_agy)).save()
    monkeypatch.setattr(targets, "discover_windows", lambda provider="codex", **kw: [])
    desk_target = [t for t in session_catalog.discover_sessions("antigravity").targets if t.id == desk_id][0]
    with pytest.raises(RuntimeError, match="Model quota exceeded"):
        session_delivery.continue_session(desk_target, "Continue", manual=True)
    deadline = time.monotonic() + 5
    while desk_target.key in session_delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)

    # 2. Concurrent second delivery while ACP job is still active is blocked cleanly.
    slow_agy = tmp_path / "agy-slow"
    slow_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m, rid = msg.get('method'), msg.get('id')\n"
        "    if m in ('initialize', 'session/resume'):\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n"
        "    elif m == 'session/prompt':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_thought_chunk'}}}), flush=True)\n"
        "        time.sleep(1.5)\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}}), flush=True)\n"
        "    elif m == 'session/close':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n",
        encoding="utf-8",
    )
    slow_agy.chmod(0o755)
    AppConfig(antigravity_path=str(slow_agy)).save()
    detail = session_delivery.continue_session(desk_target, "First message", manual=True)
    assert "via ACP" in detail
    try:
        with pytest.raises(RuntimeError, match="Another headless continuation is already running"):
            session_delivery.continue_session(desk_target, "Duplicate message", manual=True)
    finally:
        proc = session_delivery._jobs.get(desk_target.key)
        if proc is not None:
            proc.wait(timeout=10)
        deadline = time.monotonic() + 5
        while desk_target.key in session_delivery._jobs and time.monotonic() < deadline:
            time.sleep(0.05)

    # 3. Active Desktop tab with unique matching Desktop window uses window delivery (not ACP)
    # and verifies a new user_input step in SQLite before reporting success.
    window_sent = []
    with _hold_presence_lock(monkeypatch, app_home, desk_id):
        win = Target("window", "777", "Desktop Routing Chat", instance="atspi:antigravity:1", pid=77, provider="antigravity")
        monkeypatch.setattr(targets, "discover_windows", lambda provider="codex", **kw: [win] if provider == "antigravity" else [])
        def fake_send_and_record(w, msg, ep, kd):
            window_sent.append((w.id, msg))
            with _sqlite(app_home / "conversations" / f"{desk_id}.db") as db:
                db.execute("INSERT INTO steps VALUES (?,?,?)", (1, 14, _pb_bytes(1, _pb_bytes(2, msg.encode("utf-8")))))
        monkeypatch.setattr(target_delivery, "_send_window", fake_send_and_record)
        active_target = [t for t in session_catalog.discover_sessions("antigravity").targets if t.id == desk_id][0]
        assert active_target.status == "Open in Antigravity Desktop"
        win_detail = session_delivery.continue_session(active_target, "Active tab message", manual=True)
        assert "Antigravity Desktop window accepted" in win_detail
        assert window_sent == [("777", "Active tab message")]


def test_antigravity_desktop_window_uses_mod_enter_and_logs_red_error_when_unsent(tmp_path, monkeypatch):
    from recharge_ai_task import activity, target_delivery, wayland_input

    monkeypatch.setattr(wayland_input, "verify_focused_composer", lambda *_args, **_kwargs: None)

    app_home = tmp_path / "antigravity"
    desktop_cfg = tmp_path / "antigravity-desktop"
    desktop_cfg.mkdir(parents=True)
    (desktop_cfg / "app_storage.json").write_text(json.dumps({"sendMessageShortcut": "modEnter"}), encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_DESKTOP_CONFIG_DIR", str(desktop_cfg))
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(app_home))
    assert antigravity.antigravity_send_shortcut() == "modEnter"

    cwd = tmp_path / "proj"
    cwd.mkdir()
    (app_home / "conversations").mkdir(parents=True)
    (app_home / "presence").mkdir(parents=True)
    desk_id = str(uuid.uuid4())
    db_file = app_home / "conversations" / f"{desk_id}.db"
    _make_steps_db(db_file, [(0, 14, _pb_bytes(1, _pb_bytes(2, b"Initial prompt")))])
    with _sqlite(app_home / "conversation_summaries.db") as db:
        db.execute("""CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT,
            last_user_input_time TEXT, workspace_uris TEXT, status TEXT, parent_conversation_id TEXT, killed INTEGER)""")
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?)", (
            desk_id, "Active Shortcut Chat", "Active Shortcut Chat", "2026-12-07 12:00:00+00:00",
            "2026-12-07 12:00:00+00:00", json.dumps([cwd.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "", 0,
        ))

    with _hold_presence_lock(monkeypatch, app_home, desk_id):
        win = Target("window", "4242", "Active Shortcut Chat", instance=":0:77", pid=77, provider="antigravity")
        monkeypatch.setattr(targets, "discover_windows", lambda provider="codex", **kw: [win] if provider == "antigravity" else [])
        monkeypatch.setattr(target_delivery, "discover_windows", lambda provider="codex", **kw: [win] if provider == "antigravity" else [])
        monkeypatch.setattr(session_delivery.shutil, "which", lambda name: "/usr/bin/xdotool" if name == "xdotool" else None)
        monkeypatch.setattr(target_delivery.sys, "platform", "linux")
        monkeypatch.setattr(target_delivery.subprocess, "check_output", lambda *_a, **_kw: "4242\n")
        monkeypatch.setattr(session_delivery.subprocess, "check_output", lambda *_a, **_kw: "4242\n")

        # 1. With sendMessageShortcut=modEnter, _send_window holds Control_L across Return in LIFO order;
        # when SQLite confirms, send succeeds.
        commands = []
        def run_confirm(args, **_kw):
            commands.append(args)
            if args == ["xdotool", "keyup", "Control_L"]:
                with _sqlite(db_file) as db:
                    db.execute("INSERT INTO steps VALUES (?,?,?)", (1, 14, _pb_bytes(1, _pb_bytes(2, b"Continue"))))
        monkeypatch.setattr(target_delivery.subprocess, "run", run_confirm)

        active_target = replace(
            [t for t in session_catalog.discover_sessions("antigravity").targets if t.id == desk_id][0],
            send_prompt=True, send_goal=False,
        )
        res_ok = target_delivery.send_signals([active_target], "Continue", manual=True, key_delay=0)[0]
        assert res_ok.success and not res_ok.uncertain
        assert ["xdotool", "keydown", "--clearmodifiers", "Control_L"] in commands
        assert ["xdotool", "key", "--delay", "40", "Return"] in commands
        assert ["xdotool", "keyup", "Control_L"] in commands
        assert commands.index(["xdotool", "keydown", "--clearmodifiers", "Control_L"]) < commands.index(["xdotool", "key", "--delay", "40", "Return"]) < commands.index(["xdotool", "keyup", "Control_L"])
        assert ["xdotool", "key", "--clearmodifiers", "Return"] not in commands

        # 1b. With sendMessageShortcut=modEnter, if the first Ctrl+Enter does not confirm,
        # verification retries Ctrl+Enter once while the window still has focus.
        retry_state = {"ups": 0}
        orig_verify_retry = session_delivery._send_and_verify_antigravity_window
        monkeypatch.setattr(
            session_delivery, "_send_and_verify_antigravity_window",
            lambda *a, **kw: orig_verify_retry(*a, **{**kw, "verify_timeout": 0.4}),
        )
        def run_retry(args, **_kw):
            if args == ["xdotool", "keyup", "Control_L"]:
                retry_state["ups"] += 1
                if retry_state["ups"] == 2:
                    with _sqlite(db_file) as db:
                        db.execute("INSERT INTO steps VALUES (?,?,?)", (2, 14, _pb_bytes(1, _pb_bytes(2, b"Retried"))))
        monkeypatch.setattr(target_delivery.subprocess, "run", run_retry)
        res_retry = target_delivery.deliver_targets([active_target], "Retried", manual=True, key_delay=0)[0]
        assert res_retry.success and retry_state["ups"] == 2
        monkeypatch.setattr(session_delivery, "_send_and_verify_antigravity_window", orig_verify_retry)

        # 2. If text is typed into the box but NOT submitted (no SQLite step or run state change),
        # delivery MUST NOT log green accepted/verified — it must raise DeliveryUncertain and log RED (error).
        orig_verify = session_delivery._send_and_verify_antigravity_window
        monkeypatch.setattr(
            session_delivery, "_send_and_verify_antigravity_window",
            lambda *a, **kw: orig_verify(*a, **{**kw, "verify_timeout": 0.25}),
        )
        monkeypatch.setattr(target_delivery.subprocess, "run", lambda args, **_kw: None)
        res_fail = target_delivery.send_signals([active_target], "Still unsent", manual=True, key_delay=0)[0]
        assert not res_fail.success and res_fail.uncertain and not res_fail.retryable
        assert "did not confirm" in res_fail.detail

        events = activity.ActivityLog().read()
        recent = [e for e in events if e["message"] == "Still unsent" or "did not confirm" in e["detail"]]
        assert recent
        for ev in recent:
            if ev["status"] != "attempting":
                text, level = activity.display_event(ev)
                assert level == "error", f"Expected red error log, got {level}: {text}"
                assert ev["status"] == "uncertain"

        # 3. Direct Antigravity window target also verifies SQLite and rejects unconfirmed sends as red error.
        win_target = replace(win, send_prompt=True, send_goal=False)
        win_fail = target_delivery.deliver_targets([win_target], "Window unsent", key_delay=0)[0]
        assert not win_fail.success and win_fail.uncertain and not win_fail.retryable

        # 4. Unconfigured shortcut tries Return first, then falls back to LIFO Ctrl+Return when SQLite has not advanced.
        (desktop_cfg / "app_storage.json").unlink()
        fallback_cmds = []
        def run_fallback(args, **_kw):
            fallback_cmds.append(args)
            if args == ["xdotool", "keyup", "Control_L"]:
                with _sqlite(db_file) as db:
                    db.execute("INSERT INTO steps VALUES (?,?,?)", (3, 14, _pb_bytes(1, _pb_bytes(2, b"Fallback"))))
        monkeypatch.setattr(target_delivery.subprocess, "run", run_fallback)
        res_fb = target_delivery.deliver_targets([active_target], "Fallback", manual=True, key_delay=0)[0]
        assert res_fb.success
        assert ["xdotool", "key", "--clearmodifiers", "Return"] in fallback_cmds
        assert ["xdotool", "keydown", "--clearmodifiers", "Control_L"] in fallback_cmds
        assert ["xdotool", "key", "--delay", "40", "Return"] in fallback_cmds
        assert ["xdotool", "keyup", "Control_L"] in fallback_cmds


def test_codex_window_respects_cmd_or_ctrl_enter_keybinding(tmp_path, monkeypatch):
    from recharge_ai_task import target_delivery

    codex_dir = tmp_path / "codex-home"
    codex_dir.mkdir()
    (codex_dir / "keybindings.json").write_text(json.dumps([
        {"command": "composer.submit", "key": "CmdOrCtrl+Enter"},
    ]), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))

    win = Target("window", "99", "Codex", instance=":0:55", pid=55, provider="codex")
    commands = []
    monkeypatch.setattr(target_delivery.sys, "platform", "linux")
    monkeypatch.setattr(target_delivery, "discover_windows", lambda *a, **kw: [win])
    monkeypatch.setattr(target_delivery.subprocess, "run", lambda args, **_kw: commands.append(args))
    monkeypatch.setattr(target_delivery.subprocess, "check_output", lambda *_a, **_kw: "99\n")

    res = target_delivery.deliver_targets([win], "Continue Codex", key_delay=0)[0]
    assert res.success
    assert commands[-3:] == [
        ["xdotool", "keydown", "--clearmodifiers", "Control_L"],
        ["xdotool", "key", "--delay", "40", "Return"],
        ["xdotool", "keyup", "Control_L"],
    ]


def test_antigravity_acp_rejects_cancelled_stop_and_honors_configured_auto_mode(tmp_path, monkeypatch):
    app_home = tmp_path / "antigravity"
    cfg_home = tmp_path / "antigravity-config"
    cfg_home.mkdir(parents=True)
    (cfg_home / "config.json").write_text(json.dumps({
        "userSettings": {"permissionPreset": "AGENT_PERMISSION_PRESET_AUTO"}
    }), encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(app_home))
    monkeypatch.setenv("ANTIGRAVITY_CONFIG_HOME", str(cfg_home))

    cwd = tmp_path / "proj"
    cwd.mkdir()
    (app_home / "conversations").mkdir(parents=True)
    desk_id = str(uuid.uuid4())
    db_file = app_home / "conversations" / f"{desk_id}.db"
    _make_steps_db(db_file, [(0, 14, _pb_bytes(1, _pb_bytes(2, b"Initial")))])
    with _sqlite(app_home / "conversation_summaries.db") as db:
        db.execute("""CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, last_modified_time TEXT,
            workspace_uris TEXT, status TEXT, parent_conversation_id TEXT, killed INTEGER)""")
        db.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?)", (
            desk_id, "ACP Cancel Check", "ACP Cancel Check", "2026-12-07 12:00:00+00:00",
            json.dumps([cwd.as_uri()]), "CASCADE_RUN_STATUS_IDLE", "", 0,
        ))

    # 1. Cancelled stopReason with only a non-user step (step_type=101) MUST fail instead of reporting green success.
    cancel_trace = tmp_path / "cancel_trace.jsonl"
    cancel_agy = tmp_path / "agy-cancel"
    cancel_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sqlite3, sys\n"
        f"trace = open({str(cancel_trace)!r}, 'a', encoding='utf-8')\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    trace.write(json.dumps(msg) + '\\n'); trace.flush()\n"
        "    m, rid = msg.get('method'), msg.get('id')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n"
        "    elif m == 'session/resume':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'modes': {'currentModeId': 'default', 'availableModes': [{'id': 'default'}, {'id': 'auto'}]}}}), flush=True)\n"
        "    elif m == 'session/set_mode':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n"
        "    elif m == 'session/prompt':\n"
        f"        db = sqlite3.connect({str(db_file)!r})\n"
        "        try:\n"
        "            with db:\n"
        "                db.execute('INSERT INTO steps VALUES (1, 101, ?)', (b'notice',))\n"
        "        finally:\n"
        "            db.close()\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'cancelled'}}), flush=True)\n"
        "    elif m == 'session/close':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n",
        encoding="utf-8",
    )
    cancel_agy.chmod(0o755)
    AppConfig(antigravity_path=str(cancel_agy)).save()
    monkeypatch.setattr(targets, "discover_windows", lambda provider="codex", **kw: [])
    desk_target = [t for t in session_catalog.discover_sessions("antigravity").targets if t.id == desk_id][0]
    with pytest.raises(RuntimeError, match="cancelled"):
        session_delivery.continue_session(desk_target, "Continue", manual=True)
    deadline = time.monotonic() + 5
    while desk_target.key in session_delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)

    sent_methods = [json.loads(line) for line in cancel_trace.read_text(encoding="utf-8").splitlines()]
    assert any(m.get("method") == "session/set_mode" and m["params"]["modeId"] == "auto" for m in sent_methods)


def test_antigravity_queued_chat_creates_and_promotes_native_session(tmp_path, monkeypatch):
    home = tmp_path / "antigravity-cli"
    home.mkdir()
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(home))
    project_dir = tmp_path / "new-proj"
    project_dir.mkdir()
    cid = str(uuid.uuid4())
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"print(json.dumps({{'event': 'init', 'conversation_id': {cid!r}}}), flush=True)\n"
        f"print(json.dumps({{'event': 'step_update', 'step_update': {{'conversation_id': {cid!r}, 'step_index': 0, 'state': 'DONE', 'step_type': 'user_input'}}}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    AppConfig(antigravity_path=str(fake_agy)).save()

    req = NewChatRequest("antigravity", str(project_dir), message="Hello", goal="Complete goal", project_id="proj-1", project_name="Proj 1")
    queued = queued_chats.queue_chat(req).target
    assert queued.signal_actions() == (True, True)
    result = queued_chats.execute(queued, "fallback")
    assert result.success and not result.uncertain
    state = queued_chats.snapshot(queued.key)
    assert state["phase"] == "started"
    assert state["actual"]["id"] == cid
    assert set(state["completed"]) == {"goal", "prompt"}
