"""OpenCode terminal launch, recovery, isolation and documented limitations."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from recharge_ai_task import cli, opencode, providers, targets, watch, wrapper
from recharge_ai_task.config import AppConfig


def test_executable_discovery(tmp_path, monkeypatch):
    executable = tmp_path / 'opencode'
    executable.touch()
    monkeypatch.setenv('OPENCODE_CLI_PATH', str(executable))
    assert opencode.discover_opencode() == str(executable)
    assert opencode.discover_opencode(str(executable)) == str(executable)
    with pytest.raises(FileNotFoundError, match='OpenCode'):
        opencode.discover_opencode(str(tmp_path / 'missing'))
    monkeypatch.delenv('OPENCODE_CLI_PATH')
    monkeypatch.setattr(opencode.shutil, 'which', lambda _: None)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    binary = tmp_path / '.opencode/bin/opencode'
    binary.parent.mkdir(parents=True)
    binary.touch()
    assert opencode.discover_opencode() == str(binary)


def test_cli_settings_and_arguments_are_independent(monkeypatch):
    AppConfig(codex_args=['codex-only'], opencode_args=['--session', 'chosen']).save()
    assert cli.main(['configure', '--provider', 'opencode', '--opencode', '/custom/opencode']) == 0
    saved = AppConfig.load()
    assert saved.provider == 'opencode' and saved.opencode_path == '/custom/opencode'
    captured = []
    monkeypatch.setattr(cli, 'run_wrapper', lambda cfg: captured.append(cfg) or 0)
    assert cli.main(['run']) == 0
    assert captured[0].opencode_args == ['--session', 'chosen']
    assert captured[0].opencode_path == '/custom/opencode'
    assert wrapper._continue_prompt(captured[0], True) == 'Continue, and ping subagents if needed.'
    assert cli.main(['run', '--provider', 'opencode', '--opencode', '/other', '--', '--continue']) == 0
    assert captured[1].opencode_path == '/other' and captured[1].opencode_args == ['--continue']


def test_no_codex_quota_or_discovery_fallback(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, 'discover_codex', lambda *_: pytest.fail('Codex discovery'))
    monkeypatch.setattr(targets, 'discover_windows', lambda *_: pytest.fail('Guessed desktop identity'))
    assert cli.main(['quota', '--provider', 'opencode']) == 1
    assert 'model provider' in capsys.readouterr().err
    # Discovery reads only the local OpenCode store (empty fixture here),
    # never Codex windows or another provider's quota.
    inventory = targets.discover_targets('opencode')
    assert not inventory.targets and not inventory.warnings
    assert watch.run_desktop_watch(watch.WatchConfig(provider='opencode')) == 1
    assert 'Choose signal targets first' in capsys.readouterr().err


def test_installed_provider_detection(monkeypatch, tmp_path):
    monkeypatch.setattr(opencode, 'discover_opencode', lambda *_: '/native/opencode')
    assert providers.installed_providers(AppConfig())['opencode'] == '/native/opencode'


def test_limit_chunks_unknown_time_and_native_retry():
    watcher = opencode.OpenCodeLimitWatcher()
    assert watcher.feed('\x1b[31mRate limit reached; try again in ') is None
    reset, raw = watcher.feed('2 seconds\x1b[0m\n')
    assert reset > 0 and raw == '2 seconds'
    watcher.reset()
    assert watcher.feed('Rate limit reached; try again at someday\n') is None
    watcher.reset()
    assert watcher.feed('Rate limit reached\n') is None
    assert watcher.feed('retrying in 2s attempt #1\n') is None
    assert watcher.native_retry
    assert watcher.feed('some output\n') is None
    assert watcher.feed('Rate limit reached; try again in 3 seconds\n')
    assert not watcher.native_retry


@pytest.mark.parametrize('manual,native', [(True, False), (False, True)])
def test_pending_wait_cancelled_by_input_or_native_retry(manual, native):
    user_input = threading.Event()
    if manual:
        user_input.set()
    class Pty:
        def isalive(self): return True
        def read(self, _): return 'Rate limit reached; retrying in 2s attempt #1\n'
    watcher = opencode.OpenCodeLimitWatcher()
    assert wrapper.wait_for_opencode_reset(Pty(), wrapper.StopEvent(), sys.maxsize,
                                           watcher, 0, user_input) is None
    assert watcher.native_retry == native


def test_later_limit_extends_timer(monkeypatch):
    now = [100]
    monkeypatch.setattr(wrapper.time, 'time', lambda: now[0])
    watcher = opencode.OpenCodeLimitWatcher()
    monkeypatch.setattr(watcher, 'feed', lambda _: (103, '3 seconds'))
    class Pty:
        def isalive(self): return True
        def read(self, _):
            now[0] += 1
            return 'later limit' if now[0] == 101 else ''
    assert wrapper.wait_for_opencode_reset(Pty(), wrapper.StopEvent(), 102, watcher, 1,
                                           threading.Event()) is True
    assert now[0] == 104


def test_tray_launches_opencode_without_codex_goal(monkeypatch):
    monkeypatch.setenv('PYSTRAY_BACKEND', 'dummy')
    from recharge_ai_task import tray
    AppConfig(provider='opencode', opencode_path='/opencode', opencode_args=['--session', 'selected']).save()
    calls = []
    class Process:
        def poll(self): return None
    monkeypatch.setattr(tray, '_resolve_cli_exe', lambda: ['recharge-ai-task-cli'])
    monkeypatch.setattr(tray, '_console_command', lambda args: args)
    monkeypatch.setattr(tray.subprocess, 'Popen', lambda args, **kw: calls.append(args) or Process())
    app = tray.TrayApp()
    monkeypatch.setattr(app, '_watch_process', lambda: None)
    app.start_goal()
    assert calls == [['recharge-ai-task-cli', 'run', '--provider', 'opencode', '--no-goal',
                      '--opencode', '/opencode', '--', '--session', 'selected']]


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX PTY fixture')
@pytest.mark.parametrize('native_retry', [False, True])
def test_actual_pty_recovery_and_native_retry_ownership(tmp_path, native_retry):
    binary = tmp_path / 'opencode'
    receipt = tmp_path / 'receipt'
    binary.write_text(f'''#!{sys.executable}
import select,sys,time
from pathlib import Path
print("Rate limit reached; try again in 1 seconds",flush=True)
if {native_retry!r}:
 print("retrying in 1s attempt #1",flush=True)
 ready,_,_=select.select([sys.stdin],[],[],3)
 Path({str(receipt)!r}).write_text('unexpected' if ready else 'native retry only')
else:
 message=input()
 Path({str(receipt)!r}).write_text(message)
''')
    binary.chmod(0o755)
    result = subprocess.run([sys.executable, '-m', 'recharge_ai_task.cli', 'run', '--provider', 'opencode',
                             '--opencode', str(binary), '--goal', '--grace', '0'],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert receipt.read_text() == ('native retry only' if native_retry else 'Continue, and ping subagents if needed.')
    assert '/goal resume' not in result.stdout + result.stderr


def test_native_retry_split_across_chunks():
    watcher = opencode.OpenCodeLimitWatcher()
    assert watcher.feed('Retry') is None
    assert watcher.feed('ing in 2 seconds') is None
    assert watcher.native_retry


def test_noninteractive_command_reports_error_without_traceback(monkeypatch, capsys):
    monkeypatch.setattr(opencode, 'discover_opencode', lambda *_: '/fixture/opencode')
    assert cli.main(['run', '--provider', 'opencode', '--', 'run', 'Continue']) == 1
    assert 'requires a local interactive terminal' in capsys.readouterr().err


def test_opencode_split_limit_after_native_retry_quota_banner_subcommands_and_projects(tmp_path, monkeypatch):
    import sqlite3
    from recharge_ai_task import projects

    # Split stopped-limit banner arriving after a native retry must still clear native_retry.
    watcher = opencode.OpenCodeLimitWatcher()
    assert watcher.feed('Rate limit reached; retrying in 2s attempt #1\n') is None
    assert watcher.native_retry
    assert watcher.feed('Rate limit reached; try again in ') is None
    assert watcher.native_retry
    detected = watcher.feed('4 seconds\n')
    assert detected is not None and detected[1] == '4 seconds'
    assert not watcher.native_retry

    # Quota exceeded banners with explicit reset durations are recognized.
    watcher.reset()
    quota_hit = watcher.feed('Quota exceeded; try again in 5 minutes\n')
    assert quota_hit is not None and quota_hit[1] == '5 minutes'

    # OpenCode v2.0.27 non-interactive subcommands are rejected while interactive `mini` is allowed.
    monkeypatch.setattr(opencode, 'discover_opencode', lambda *_: '/fixture/opencode')
    for sub in ('auth', 'mcp', 'models', 'stats', 'session', 'service', 'upgrade', 'update', 'debug', 'plugin', 'pair'):
        assert cli.main(['run', '--provider', 'opencode', '--', sub]) == 1

    # Existing non-archived project worktrees from opencode.db surface in project catalog, skipping '/' and archived rows.
    repo = tmp_path / 'my-opencode-repo'
    repo.mkdir()
    archived_repo = tmp_path / 'archived-repo'
    archived_repo.mkdir()
    missing_repo = tmp_path / 'missing-repo'
    db_path = tmp_path / 'xdg-opencode' / 'opencode' / 'opencode.db'
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT, time_archived INTEGER)")
        db.executemany("INSERT INTO project VALUES (?,?,?,?)", [
            ('global', '/', None, None),
            ('p1', str(repo), 'My OpenCode App', None),
            ('p2', str(archived_repo), 'Archived App', 1700000000),
            ('p3', str(missing_repo), 'Deleted App', None),
        ])
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'xdg-opencode'))
    loaded = projects.load_projects('opencode').projects
    assert [(p.name, p.roots) for p in loaded] == [('My OpenCode App', (str(repo),))]


def _opencode_fixture(tmp_path, monkeypatch):
    """Build a V2-shaped opencode.db under the isolated XDG_DATA_HOME."""
    import json, os, sqlite3, time
    home = Path(os.environ['XDG_DATA_HOME']) / 'opencode'
    home.mkdir(parents=True, exist_ok=True)
    repo = tmp_path / 'repo-one'; repo.mkdir(exist_ok=True)
    moved = tmp_path / 'repo-moved'; moved.mkdir(exist_ok=True)
    now_ms = int(time.time() * 1000)
    db_path = home / 'opencode.db'
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT, time_archived INTEGER)")
        db.execute("INSERT INTO project VALUES ('p1', ?, NULL, NULL)", (str(repo),))
        db.execute("""CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
            slug TEXT, directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER,
            time_idle INTEGER, idle_outcome TEXT, time_archived INTEGER)""")
        db.execute("""CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT,
            time_created INTEGER, data TEXT)""")
        sessions = [
            ('ses_top', 'p1', None, 'happy-otter', str(repo), 'Real chat title', now_ms - 5000, now_ms - 4000, now_ms - 4000, 'succeeded', None),
            ('ses_child', 'p1', 'ses_top', 'child-slug', str(repo), 'Subagent work', now_ms - 3000, now_ms - 2000, now_ms - 2000, 'succeeded', None),
            ('ses_arch', 'p1', None, 'old-slug', str(repo), 'Archived chat', now_ms - 9000, now_ms - 8000, now_ms - 8000, 'succeeded', now_ms),
            ('ses_untitled', 'p-moved-missing', None, 'quiet-fox', str(moved), None, now_ms - 2000, now_ms - 1000, None, None, None),
            ('ses_quota', 'missing-project', None, 'limited-fox', str(moved), 'Stopped by quota', now_ms - 7000, now_ms - 6000, now_ms - 6000, 'failed', None),
        ]
        db.executemany("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)", sessions)
        db.execute("INSERT INTO session_message VALUES ('m1','ses_untitled','user',?,?)",
                   (now_ms - 2000, json.dumps({"text": "Please fix the flaky rendering test"})))
        db.execute("INSERT INTO session_message VALUES ('m0','ses_top','idle',?,?)",
                   (now_ms - 4000, json.dumps({"outcome": "succeeded"})))
        db.execute("INSERT INTO session_message VALUES ('m2','ses_quota','idle',?,?)",
                   (now_ms - 6000, json.dumps({"outcome": "failed",
                       "error": {"type": "provider.quota", "message": "Free usage limit reached"}})))
    return home, repo, moved


def test_dashboard_discovery_titles_projects_and_filtering(tmp_path, monkeypatch):
    from recharge_ai_task import session_catalog
    home, repo, moved = _opencode_fixture(tmp_path, monkeypatch)
    inventory = targets.discover_targets('opencode')
    by_id = {t.id: t for t in inventory.targets}
    assert set(by_id) == {'ses_top', 'ses_untitled', 'ses_quota'}  # child + archived skipped
    assert by_id['ses_top'].title == 'Real chat title'
    assert by_id['ses_top'].project_name == 'repo-one'  # name is NULL -> worktree basename
    assert by_id['ses_top'].cwd == str(repo)
    assert by_id['ses_top'].provider == 'opencode' and by_id['ses_top'].kind == 'session'
    assert by_id['ses_top'].endpoint == str(home / 'opencode.db')
    assert by_id['ses_untitled'].title == 'Please fix the flaky rendering test'  # first user message
    assert by_id['ses_untitled'].project_name == 'repo-moved'  # session directory basename
    assert by_id['ses_quota'].task_status == 'Error' and by_id['ses_quota'].project_name == 'repo-moved'
    fresh = session_catalog.validate_session(by_id['ses_top'])
    assert fresh.title == 'Real chat title'
    assert session_catalog.quota_profile_matches(by_id['ses_top'])
    assert opencode.session_limit_state(home, 'ses_quota') == 'quota'
    assert opencode.session_limit_state(home, 'ses_top') == 'idle'
    assert opencode.user_message_count(home, 'ses_top') == 0
    # Session-derived project surfaces even though its directory is not the stored worktree.
    from recharge_ai_task import projects
    loaded = projects.load_projects('opencode').projects
    assert {p.name for p in loaded} == {'repo-one', 'repo-moved'}


def test_legacy_json_storage_discovery(tmp_path, monkeypatch):
    import json, os, time
    home = Path(os.environ['XDG_DATA_HOME']) / 'opencode'
    folder = home / 'storage' / 'session' / 'proj1'
    folder.mkdir(parents=True)
    repo = tmp_path / 'legacy-repo'; repo.mkdir()
    now_ms = int(time.time() * 1000)
    (folder / 'ses_legacy.json').write_text(json.dumps({
        "id": "ses_legacy", "title": "Old JSON chat", "directory": str(repo),
        "time": {"created": now_ms - 2000, "updated": now_ms - 1000}}))
    (folder / 'ses_child.json').write_text(json.dumps({
        "id": "ses_child", "parentID": "ses_legacy", "title": "Child", "directory": str(repo),
        "time": {"created": now_ms - 1000, "updated": now_ms}}))
    inventory = targets.discover_targets('opencode')
    assert [(t.id, t.title, t.project_name) for t in inventory.targets] == [
        ('ses_legacy', 'Old JSON chat', 'legacy-repo')]


def _fake_opencode(tmp_path, monkeypatch, *, fail=False, api=True):
    import os
    capture = tmp_path / 'capture.json'
    fake = tmp_path / 'fake-opencode'
    fake.write_text(f'''#!{sys.executable}
import json, os, sqlite3, sys, time
args = sys.argv[1:]
stdin_text = sys.stdin.read()
open({str(capture)!r}, "w").write(json.dumps({{"args": args, "stdin": stdin_text, "cwd": os.getcwd()}}))
home = os.path.join(os.environ["XDG_DATA_HOME"], "opencode")
db = sqlite3.connect(os.path.join(home, "opencode.db"))
now = int(time.time()*1000)
if args[:2] == ["api", "post"]:
    if not {api!r}:
        print("unknown command: api", file=sys.stderr)
        raise SystemExit(1)
    path = args[2]
    payload = json.loads(args[args.index("--data") + 1]) if "--data" in args else {{}}
    if path == "/api/session":
        sid = payload.get("id") or "ses_fake_created"
        directory = (payload.get("location") or {{}}).get("directory") or os.getcwd()
        db.execute("INSERT OR IGNORE INTO session_v2 (id, project_id, slug, directory, title, time_created, time_updated) VALUES (?,?,?,?,?,?,?)",
                   (sid, "p1", "fake-slug", directory, payload.get("title"), now, now))
        db.commit(); db.close()
        print(json.dumps({{"data": {{"id": sid}}}}))
        raise SystemExit(0)
    sid = path.split("/")[3]
    message = payload.get("text", "")
    db.execute("INSERT INTO session_message (id, session_id, type, time_created, data) VALUES (?,?,?,?,?)",
               ("msg" + str(time.time_ns()), sid, "user", now, json.dumps({{"text": message}})))
    db.commit(); db.close()
    if {fail!r}:
        print("Free usage limit reached", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({{"data": {{"id": "msg_fake_1", "sessionID": sid, "payload": {{"text": message}}}}}}))
    raise SystemExit(0)
sid = args[args.index("--session") + 1] if "--session" in args else "ses_new"
message = args[-1] if args and not args[-1].startswith("-") else ""
db.execute("INSERT OR IGNORE INTO session_v2 (id, project_id, slug, directory, title, time_created, time_updated) VALUES (?,?,?,?,?,?,?)",
           (sid, "p1", "fake-slug", os.getcwd(), None, now, now))
db.execute("INSERT INTO session_message (id, session_id, type, time_created, data) VALUES (?,?,?,?,?)",
           ("msg" + str(time.time_ns()), sid, "user", now, json.dumps({{"text": message}})))
db.commit(); db.close()
if {fail!r}:
    print(json.dumps({{"type": "error", "sessionID": sid, "error": {{"type": "provider.quota", "message": "Free usage limit reached"}}}}))
    raise SystemExit(1)
print(json.dumps({{"type": "text", "sessionID": sid, "part": {{"type": "text", "text": "OK"}}}}))
''')
    fake.chmod(0o755)
    monkeypatch.setenv('FAKE_CAPTURE', str(capture))
    AppConfig(opencode_path=str(fake)).save()
    return fake, capture


def test_headless_delivery_records_message_and_devnull_stdin(tmp_path, monkeypatch):
    from recharge_ai_task import session_delivery
    home, repo, moved = _opencode_fixture(tmp_path, monkeypatch)
    fake, capture = _fake_opencode(tmp_path, monkeypatch)
    target = next(t for t in targets.discover_targets('opencode').targets if t.id == 'ses_top')
    detail = session_delivery.continue_session(target, 'Resume the rendering work\nsecond line', manual=True, timeout=20)
    assert 'accepted' in detail and 'msg_fake_1' in detail
    seen = json.loads(capture.read_text())
    assert seen['args'][:3] == ['api', 'post', '/api/session/ses_top/prompt']
    payload = json.loads(seen['args'][seen['args'].index('--data') + 1])
    assert payload == {'text': 'Resume the rendering work\nsecond line'}  # exact, unquoted
    assert seen['stdin'] == ''
    assert seen['cwd'] == str(repo)
    assert opencode.user_message_count(home, 'ses_top') == 1
    import sqlite3 as _sq
    with _sq.connect(home / 'opencode.db') as db:
        stored = json.loads(db.execute(
            "SELECT data FROM session_message WHERE session_id='ses_top' AND type='user'").fetchone()[0])
    assert stored['text'] == 'Resume the rendering work\nsecond line'
    # Opening a chat uses the interactive resume form.
    args, _env = session_delivery.session_command(target)
    assert args == [str(fake), '--session', 'ses_top']


def test_headless_delivery_unconfirmed_after_recording_is_uncertain(tmp_path, monkeypatch):
    from recharge_ai_task import session_delivery
    from recharge_ai_task.codex_ipc import DeliveryUncertain
    home, repo, moved = _opencode_fixture(tmp_path, monkeypatch)
    _fake_opencode(tmp_path, monkeypatch, fail=True)
    target = next(t for t in targets.discover_targets('opencode').targets if t.id == 'ses_top')
    with pytest.raises(DeliveryUncertain, match='check the chat before retrying'):
        session_delivery.continue_session(target, 'Continue please', manual=True, timeout=20)
    assert opencode.user_message_count(home, 'ses_top') == 1  # recorded despite unconfirmed admission


def test_new_opencode_chat_headless_creation(tmp_path, monkeypatch):
    from recharge_ai_task import new_chat
    home, repo, moved = _opencode_fixture(tmp_path, monkeypatch)
    _fake_opencode(tmp_path, monkeypatch)
    allocated = []
    result = new_chat.start_chat(new_chat.NewChatRequest('opencode', str(repo), message='Start the new work'),
                                 allocated=allocated.append)
    assert result.target is not None and result.target.provider == 'opencode'
    assert result.target.id == 'ses_fake_created'
    assert [t.id for t in allocated] == [result.target.id]
    assert opencode.user_message_count(home, result.target.id) == 1
    assert result.target.cwd == str(repo.resolve()) or result.target.cwd == str(repo)


def test_watch_resumes_only_quota_stopped_sessions(tmp_path, monkeypatch):
    from recharge_ai_task.target_delivery import DeliveryResult
    from recharge_ai_task.pty_backend import StopEvent
    home, repo, moved = _opencode_fixture(tmp_path, monkeypatch)
    found = {t.id: t for t in targets.discover_targets('opencode').targets}
    quota_target = found['ses_quota'].with_preferences(
        type('S', (), {'send_prompt': True, 'send_goal': False, 'custom_prompt': None,
                       'custom_prompt_once': '', 'prompt_limit': None, 'goal_limit': None})())
    AppConfig(mode='desktop', provider='opencode', desktop_targets=[quota_target.to_dict()],
              recipient_keys=[quota_target.key]).save()
    stop = StopEvent()
    calls = []
    def fake_send_signals(ts, message, **kwargs):
        calls.append(([t.id for t in ts], message))
        stop.set()
        return [DeliveryResult(ts[0], True, 'accepted')]
    monkeypatch.setattr(watch, 'send_signals', fake_send_signals)
    config = watch.WatchConfig(provider='opencode', desktop_targets=(quota_target,),
                               grace_seconds=0, poll_seconds=1,
                               settings_provider=AppConfig.load)
    assert watch.run_desktop_watch(config, stop) == 0
    assert calls == [(['ses_quota'], AppConfig.load().continue_prompt)]


def test_provider_status_and_followup_capability(tmp_path, monkeypatch):
    from recharge_ai_task import provider_monitor
    from recharge_ai_task.followup_queue import provider_queue_capability, add_followup
    from recharge_ai_task.config import TERMINAL_PROVIDERS
    assert 'opencode' not in TERMINAL_PROVIDERS
    home, repo, moved = _opencode_fixture(tmp_path, monkeypatch)
    found = {t.id: t for t in targets.discover_targets('opencode').targets}
    target = found['ses_top']
    config = AppConfig()
    status = provider_monitor.provider_status(
        'opencode', targets=[target], config=config, usage={}, quota=None,
        installed=True, now=0)
    assert status['terminal_only'] is False and status['windows'] == []
    assert 'No shared quota' in status['availability']
    assert status['selection'].startswith('1 selected target')
    cap = provider_queue_capability(target)
    assert cap.supported and not cap.supports_goal and not cap.native_messages
    item = add_followup(target, kind='message', text='Then run the tests')
    assert item.status == 'queued'
    with pytest.raises(ValueError, match='does not support queued Goals'):
        add_followup(target, kind='goal', text='Ship it')


def test_watcher_new_reset_phrasings():
    watcher = opencode.OpenCodeLimitWatcher()
    hit = watcher.feed('Usage limit reached; resets at 4:30 PM\n')
    assert hit is not None and hit[1] == '4:30 PM'
    watcher.reset()
    hit = watcher.feed('Rate limit exceeded; retry after 3 minutes\n')
    assert hit is not None and hit[1] == '3 minutes'
    watcher.reset()
    assert watcher.feed('Free usage limit reached. Subscribe to continue.\n') is None  # no time invented


def test_unsupported_api_fallback_closes_claim_once(tmp_path, monkeypatch):
    import time
    from recharge_ai_task import session_delivery
    home, repo, moved = _opencode_fixture(tmp_path, monkeypatch)
    _fake_opencode(tmp_path, monkeypatch, api=False)
    target = next(item for item in targets.discover_targets('opencode').targets if item.id == 'ses_top')
    assert 'accepted' in session_delivery.continue_session(target, 'Continue', manual=True, timeout=5)
    deadline = time.monotonic() + 5
    while target.key in session_delivery._jobs and time.monotonic() < deadline:
        time.sleep(.01)
    assert target.key not in session_delivery._jobs
    claim = session_delivery._claim_session(target, Path(os.environ['RECHARGE_AI_TASK_CONFIG_DIR']) / 'session-runs')
    os.close(claim)


def test_fallback_prompt_flags_stay_literal_and_whitespace_is_not_silently_changed():
    from recharge_ai_task.session_delivery import _opencode_prompt_args
    assert _opencode_prompt_args('Check --session other --model test') == [
        '--', 'Check', '--session', 'other', '--model', 'test']
    for message in ('Line one\nLine two', 'Keep  double spaces', '\tIndented'):
        with pytest.raises(ValueError, match='cannot preserve message whitespace'):
            _opencode_prompt_args(message)


def test_single_session_read_filters_messages_and_preserves_parity(tmp_path, monkeypatch):
    import sqlite3
    import time
    from recharge_ai_task import session_catalog

    home = tmp_path / 'opencode'
    home.mkdir()
    repo = tmp_path / 'repo'
    repo.mkdir()
    now_ms = int(time.time() * 1000)
    with sqlite3.connect(home / 'opencode.db') as db:
        db.execute("CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT, time_archived INTEGER)")
        db.execute("INSERT INTO project VALUES ('p1', ?, 'Proj One', NULL)", (str(repo),))
        db.execute("INSERT INTO project VALUES ('p2', ?, 'Proj Two', NULL)", (str(repo),))
        db.execute("""CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, slug TEXT,
            directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER,
            time_idle INTEGER, idle_outcome TEXT, time_archived INTEGER)""")
        db.execute("""CREATE TABLE session_message (
            id TEXT PRIMARY KEY, session_id TEXT, type TEXT, time_created INTEGER, data TEXT)""")
        db.executemany("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            ('ses_titled_idle', 'p1', None, 's1', str(repo), 'Titled idle', now_ms - 5000, now_ms - 1000, now_ms - 1000, 'succeeded', None),
            ('ses_titled_run', 'p1', None, 's2', str(repo), 'Titled running', now_ms - 4000, now_ms - 2000, None, None, None),
            ('ses_untitled', 'p1', None, 's3', str(repo), None, now_ms - 3000, now_ms - 3000, None, None, None),
            ('ses_other', 'p2', None, 's4', str(repo), None, now_ms - 2000, now_ms - 4000, now_ms - 4000, 'succeeded', None),
            ('ses_empty_title', 'p1', None, 's5', str(repo), '', now_ms - 1000, now_ms - 5000, now_ms - 5000, 'succeeded', None),
        ])
        db.executemany("INSERT INTO session_message VALUES (?,?,?,?,?)", [
            ('m_t1', 'ses_titled_idle', 'user', now_ms - 5000, '{corrupt-titled-idle'),
            ('m_r1', 'ses_titled_run', 'user', now_ms - 4000, '{corrupt-titled-run'),
            ('m_u1', 'ses_untitled', 'user', now_ms - 3000, '{corrupt-first'),
            ('m_u2', 'ses_untitled', 'user', now_ms - 2900, json.dumps({'text': '   '})),
            ('m_u3', 'ses_untitled', 'user', now_ms - 2800, json.dumps({'content': [{'type': 'text', 'text': 'Resolved prompt'}]})),
            ('m_u4', 'ses_untitled', 'user', now_ms - 2700, '{corrupt-after-resolved'),
            ('m_o1', 'ses_other', 'user', now_ms - 2000, '{corrupt-other'),
            ('m_o2', 'ses_other', 'user', now_ms - 1900, json.dumps({'text': 'Other prompt'})),
            ('m_e1', 'ses_empty_title', 'user', now_ms - 1000, '{corrupt-empty-title'),
        ])

    queries = []
    parsed = []
    real_connect = opencode._connect
    real_loads = json.loads

    class _RecordingConnection:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            queries.append((sql, tuple(params)))
            return self._conn.execute(sql, params)

        def close(self):
            return self._conn.close()

    def spy_connect(path):
        conn, db_path = real_connect(path)
        return (_RecordingConnection(conn), db_path) if conn is not None else (None, None)

    def spy_loads(s, *args, **kwargs):
        parsed.append(s)
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(opencode, '_connect', spy_connect)
    monkeypatch.setattr(session_catalog.json, 'loads', spy_loads)

    full = session_catalog._read_opencode_sessions(home)
    by_id = {t.id: t for t in full}
    assert set(by_id) == {'ses_titled_idle', 'ses_titled_run', 'ses_untitled', 'ses_other', 'ses_empty_title'}
    assert by_id['ses_titled_run'].task_status == 'Running'
    assert by_id['ses_untitled'].title == 'Resolved prompt'
    assert by_id['ses_untitled'].task_status == 'Running'
    assert by_id['ses_other'].title == 'Other prompt'
    assert by_id['ses_empty_title'].title == ''
    assert '{corrupt-titled-idle' not in parsed
    assert '{corrupt-titled-run' not in parsed
    assert '{corrupt-after-resolved' not in parsed
    assert '{corrupt-empty-title' not in parsed

    for sid, expected in by_id.items():
        queries.clear()
        parsed.clear()
        matches = session_catalog._read_opencode_sessions(home, session_id=sid)
        assert matches == [expected]
        msg_queries = [(sql, params) for sql, params in queries if 'FROM session_message' in sql]
        if sid in ('ses_titled_idle', 'ses_empty_title'):
            assert msg_queries == []
            assert parsed == []
        elif sid == 'ses_titled_run':
            assert len(msg_queries) == 1
            assert 'session_id=?' in msg_queries[0][0] and 'LIMIT 1' in msg_queries[0][0]
            assert msg_queries[0][1] == (sid,)
            assert parsed == []
        elif sid == 'ses_untitled':
            assert len(msg_queries) == 1
            assert 'session_id=?' in msg_queries[0][0]
            assert msg_queries[0][1] == (sid,)
            assert '{corrupt-other' not in parsed
            assert '{corrupt-after-resolved' not in parsed
            assert '{corrupt-titled-idle' not in parsed
            assert len(parsed) == 3
        elif sid == 'ses_other':
            assert len(msg_queries) == 1
            assert 'session_id=?' in msg_queries[0][0]
            assert msg_queries[0][1] == (sid,)
            assert '{corrupt-first' not in parsed
            assert len(parsed) == 2

    queries.clear()
    assert session_catalog._read_opencode_sessions(home, session_id='ses_missing') == []
    assert not any('FROM session_message' in sql or 'FROM project' in sql for sql, _ in queries)


def test_opencode_idle_parent_stays_running_for_active_started_grandchild(tmp_path):
    import sqlite3
    import time
    from recharge_ai_task import session_catalog

    home = tmp_path / 'opencode-subagents'
    home.mkdir()
    repo = tmp_path / 'repo'
    repo.mkdir()
    now_ms = int(time.time() * 1000)
    sessions = [
        ('root', None, 'Root', now_ms - 10000, now_ms - 1000, now_ms - 1000, 'succeeded', None),
        ('worker', 'root', 'Finished worker', now_ms - 9000, now_ms - 2000, now_ms - 2000, 'succeeded', None),
        ('grandchild', 'worker', 'Active nested worker', now_ms - 8000, now_ms - 500, None, None, None),
        ('archived', 'root', 'Archived active worker', now_ms - 7000, now_ms - 100, None, None, now_ms - 50),
        ('never_started', 'root', 'Never started', now_ms - 6000, now_ms - 3000, None, None, None),
        ('failed_root', None, 'Failed parent', now_ms - 5000, now_ms - 1000, now_ms - 1000, 'failed', None),
        ('failed_child', 'failed_root', 'Child after failure', now_ms - 4000, now_ms - 500, None, None, None),
    ]
    with sqlite3.connect(home / 'opencode.db') as db:
        db.execute("CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT)")
        db.execute("INSERT INTO project VALUES ('p', ?, 'Project')", (str(repo),))
        db.execute("""CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, slug TEXT,
            directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER,
            time_idle INTEGER, idle_outcome TEXT, time_archived INTEGER)""")
        db.execute("""CREATE TABLE session_message (
            id TEXT PRIMARY KEY, session_id TEXT, type TEXT, time_created INTEGER, data TEXT)""")
        db.executemany("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            (sid, 'p', parent, sid, str(repo), title, created, updated, idle, outcome, archived)
            for sid, parent, title, created, updated, idle, outcome, archived in sessions
        ])
        db.executemany("INSERT INTO session_message VALUES (?,?,?,?,?)", [
            (f'm-{sid}', sid, 'user', created, '{broken-json')
            for sid, _parent, _title, created, _updated, _idle, _outcome, _archived in sessions
            if sid != 'never_started'
        ])

    targets = {target.id: target for target in session_catalog._read_opencode_sessions(home)}
    assert set(targets) == {'root', 'failed_root'}
    assert targets['root'].task_status == 'Running'
    assert targets['failed_root'].task_status == 'Error'
    scoped = session_catalog._read_opencode_sessions(home, session_id='root')
    assert len(scoped) == 1 and scoped[0].task_status == 'Running'


def test_opencode_parent_aggregation_ignores_finished_or_archived_children():
    from recharge_ai_task import session_catalog

    rows = [
        {'id': 'root', 'parent_id': None, 'time_idle': 1, 'time_archived': None},
        {'id': 'finished', 'parent_id': 'root', 'time_idle': 2, 'time_archived': None},
        {'id': 'archived', 'parent_id': 'root', 'time_idle': None, 'time_archived': 3},
    ]

    assert session_catalog._opencode_running_parents(rows, {'finished', 'archived'}) == set()


def test_opencode_parent_aggregation_ignores_cycles():
    from recharge_ai_task import session_catalog

    rows = [
        {'id': 'a', 'parent_id': 'b', 'time_idle': None, 'time_archived': None},
        {'id': 'b', 'parent_id': 'a', 'time_idle': None, 'time_archived': None},
        {'id': 'worker', 'parent_id': 'a', 'time_idle': None, 'time_archived': None},
    ]

    assert session_catalog._opencode_running_parents(rows, {'worker'}) == set()
