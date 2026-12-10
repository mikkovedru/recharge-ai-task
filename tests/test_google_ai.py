"""Google terminal providers must remain isolated and respect native retry ownership."""
from pathlib import Path
import subprocess
import sys
import time

import pytest
from recharge_ai_task import cli, google_ai, providers, targets, watch, wrapper
from recharge_ai_task.config import AppConfig, PROVIDERS


@pytest.mark.parametrize('provider,name', [('gemini','gemini'),('antigravity','agy')])
def test_google_discovery_and_settings(tmp_path, monkeypatch, provider, name):
    executable=tmp_path/name
    executable.touch()
    monkeypatch.setenv(provider.upper()+'_CLI_PATH',str(executable))
    assert google_ai.discover_google_cli(provider)==str(executable)
    with pytest.raises(FileNotFoundError):
        google_ai.discover_google_cli(provider,str(tmp_path/'missing'))
    assert cli.main(['configure','--provider',provider,'--'+provider,str(executable)])==0
    stored=AppConfig.load()
    assert stored.provider==provider and getattr(stored,provider+'_path')==str(executable)
    setattr(stored,provider+'_args',['--model','chosen']);stored.codex_args=['codex-only'];stored.save()
    captured=[]
    monkeypatch.setattr(cli,'run_wrapper',lambda config:captured.append(config) or 0)
    assert cli.main(['run'])==0
    assert getattr(captured[0],provider+'_args')==['--model','chosen']
    assert cli.main(['run','--provider',provider,'--','--model','other'])==0
    assert getattr(captured[1],provider+'_args')==['--model','other']
    assert wrapper._continue_prompt(captured[1],True)=='Continue, and ping subagents if needed.'
    assert PROVIDERS[-1]=='opencode'


def test_gemini_never_falls_back_to_codex_or_fake_desktop_targets(monkeypatch,capsys,tmp_path):
    monkeypatch.setattr(cli,'discover_codex',lambda *_:pytest.fail('Codex fallback'))
    monkeypatch.setattr(targets,'discover_windows',lambda *_:pytest.fail('Desktop identity guessed'))
    monkeypatch.setenv('GEMINI_CLI_HOME',str(tmp_path/'gemini-home'))
    assert cli.main(['quota','--provider','gemini'])==1
    assert 'shared quota' in capsys.readouterr().err
    inventory=targets.discover_targets('gemini')
    assert not inventory.targets and not inventory.warnings
    assert watch.run_desktop_watch(watch.WatchConfig(provider='gemini'))==1
    assert 'Choose signal targets first' in capsys.readouterr().err


@pytest.mark.parametrize('banner',[
    'Individual quota reached. Resets in 139h4m36s.',
    'Usage limit reached for gemini-pro. Your quota will reset after 2h 30m.',
    'You have exhausted your capacity on this model. Please retry in 34.5 seconds.',
    'Quota exceeded. Try again in 1 minute.',
])
def test_google_explicit_reset_duration_and_stable_deadline(banner):
    watcher=google_ai.GoogleLimitWatcher()
    before=time.time()
    result=watcher.feed('\x1b[31m'+banner+'\x1b[0m\n')
    assert result and result[0]>before
    assert watcher.feed('ordinary terminal redraw\n')==result


def test_google_split_chunks_and_decimal_duration():
    watcher=google_ai.GoogleLimitWatcher()
    assert watcher.feed('You have exhausted your capacity. Please retry in ') is None
    result=watcher.feed('1.5 seconds\n')
    assert 1.3<result[0]-time.time()<=1.5
    watcher.reset()
    assert watcher.feed('Individual quota reached. Resets in 1h')
    assert watcher.feed('20m30s.\n')[0]-time.time()>4800


@pytest.mark.parametrize('banner',[
    'API error 429: resource exhausted',
    'Quota available. Resets in 5 seconds.',
    'Usage limit reached. Try again at someday.',
    'Network request failed. Retry in 1 second.',
    'Quota exceeded. Retry in 0 seconds.',
    'Usage limit reached. Resets in an hour.',
])
def test_ambiguous_errors_never_schedule_google_continuation(banner):
    assert google_ai.GoogleLimitWatcher().feed(banner) is None


@pytest.mark.parametrize('native', ['Retrying in 1s attempt #1','Switch to gemini-flash','Keep trying','Press Enter to retry'])
def test_google_native_retries_fallback_and_choice_dialogs_take_precedence(native):
    watcher=google_ai.GoogleLimitWatcher()
    assert watcher.feed('Usage limit reached. Resets in 1s.\n'+native) is None
    assert watcher.native_retry
    assert watcher.feed('\nA later explicit usage limit reached. Resets in 2s.\n')
    assert not watcher.native_retry


@pytest.mark.parametrize('provider', ['gemini','antigravity'])
@pytest.mark.parametrize('args', [['-p','task'],['--prompt=task'],['--print','task'],['--output-format','json'],['--acp'],['--remote-agent']])
def test_google_headless_and_remote_modes_are_rejected(provider,args):
    with pytest.raises(ValueError,match='local interactive terminal'):
        google_ai.validate_interactive_args(provider,args)
    google_ai.validate_interactive_args(provider,['--model','chosen','-i','interactive task'])


@pytest.mark.skipif(sys.platform=='win32',reason='POSIX PTY fixture')
@pytest.mark.parametrize('provider', ['gemini','antigravity'])
@pytest.mark.parametrize('native', [False,True])
def test_google_real_pty_continuation_and_native_retry(tmp_path,provider,native):
    executable=tmp_path/google_ai.CLI_NAMES[provider]
    receipt=tmp_path/'receipt'
    executable.write_text(f'''#!{sys.executable}
import select,sys
from pathlib import Path
print('Individual quota reached. Resets in 1s.',flush=True)
if {native!r}:
 print('Retrying in 1s attempt #1',flush=True)
 ready,_,_=select.select([sys.stdin],[],[],2)
 Path({str(receipt)!r}).write_text('unexpected' if ready else 'native retry only')
else:
 Path({str(receipt)!r}).write_text(input())
''')
    executable.chmod(0o755)
    result=subprocess.run([sys.executable,'-m','recharge_ai_task.cli','run','--provider',provider,'--'+provider,str(executable),'--goal','--grace','0'],capture_output=True,text=True,timeout=8)
    assert result.returncode==0,result.stderr
    assert receipt.read_text()==('native retry only' if native else 'Continue, and ping subagents if needed.')
    assert '/goal resume' not in result.stdout+result.stderr


@pytest.mark.parametrize('provider', ['gemini','antigravity'])
def test_google_tray_uses_own_executable_arguments_and_no_codex_goal(monkeypatch,provider):
    monkeypatch.setenv('PYSTRAY_BACKEND','dummy')
    from recharge_ai_task import tray
    config=AppConfig(provider=provider)
    setattr(config,provider+'_path','/custom/'+provider)
    setattr(config,provider+'_args',['--model','chosen']);config.save()
    calls=[]
    class Process:
        def poll(self): return None
    monkeypatch.setattr(tray,'_resolve_cli_exe',lambda:['recharge-ai-task'])
    monkeypatch.setattr(tray,'_console_command',lambda args:args)
    monkeypatch.setattr(tray.subprocess,'Popen',lambda args,**kw:calls.append(args) or Process())
    app=tray.TrayApp()
    monkeypatch.setattr(app,'_watch_process',lambda:None)
    app.start_goal()
    assert calls==[['recharge-ai-task','run','--provider',provider,'--no-goal','--'+provider,'/custom/'+provider,'--','--model','chosen']]


def test_google_pending_continuation_cancelled_by_manual_input():
    import threading
    entered=threading.Event();entered.set()
    class Pty:
        def isalive(self): return True
        def read(self,_): pytest.fail('Manual input must cancel before another read')
    assert wrapper.wait_for_opencode_reset(Pty(),wrapper.StopEvent(),sys.maxsize,
                                           google_ai.GoogleLimitWatcher(),0,entered) is None


def test_gemini_noninteractive_subcommands_rejected_and_antigravity_limitation_current():
    for sub in ('mcp', 'extensions', 'hooks', 'skills', 'help'):
        with pytest.raises(ValueError, match='local interactive terminal'):
            google_ai.validate_interactive_args('gemini', [sub])
    text = google_ai.limitation('antigravity')
    assert '/goal' in text and 'agy acp' in text and 'Native Codex Goal actions are unavailable' not in text


def _gemini_fixture(tmp_path, monkeypatch):
    import json as _json
    home = tmp_path / 'gemini-home' / '.gemini'
    monkeypatch.setenv('GEMINI_CLI_HOME', str(home.parent))
    repo = tmp_path / 'gemini-repo'
    repo.mkdir(exist_ok=True)
    chats = home / 'tmp' / 'gemini-repo' / 'chats'
    chats.mkdir(parents=True)
    (home / 'tmp' / 'gemini-repo' / '.project_root').write_text(str(repo))
    (home / 'projects.json').write_text(_json.dumps({"projects": {str(repo): "gemini-repo"}}))
    sid = '11111111-2222-3333-4444-555555555555'
    records = [
        {"sessionId": sid, "projectHash": "gemini-repo", "startTime": "2026-12-01T10:00:00.000Z",
         "lastUpdated": "2026-12-01T10:05:00.000Z", "kind": "main"},
        {"id": "m1", "timestamp": "2026-12-01T10:01:00.000Z", "type": "user",
         "content": [{"text": "Fix the flaky parser test"}]},
        {"id": "m2", "timestamp": "2026-12-01T10:05:00.000Z", "type": "gemini",
         "content": "Looking into it"},
    ]
    (chats / 'session-2026-12-01T10-00-11111111.jsonl').write_text(
        "".join(_json.dumps(r) + "\n" for r in records))
    # Subagent transcript nested under the parent must be skipped.
    sub = chats / sid
    sub.mkdir()
    (sub / '22222222-2222-3333-4444-555555555555.jsonl').write_text(_json.dumps(
        {"sessionId": "22222222-2222-3333-4444-555555555555", "kind": "subagent"}) + "\n")
    # Quota-stopped session in a legacy hash-named directory (registry resolves it).
    import hashlib
    hashed = hashlib.sha256(str(repo).encode()).hexdigest()
    qid = '33333333-2222-3333-4444-555555555555'
    qdir = home / 'tmp' / hashed / 'chats'
    qdir.mkdir(parents=True)
    qrecords = [
        {"sessionId": qid, "projectHash": hashed, "startTime": "2026-12-02T09:00:00.000Z",
         "lastUpdated": "2026-12-02T09:10:00.000Z", "kind": "main"},
        {"id": "q1", "timestamp": "2026-12-02T09:01:00.000Z", "type": "user", "content": "Continue the migration"},
        {"id": "q2", "timestamp": "2026-12-02T09:10:00.000Z", "type": "error",
         "content": "429 RESOURCE_EXHAUSTED: quota exceeded for this model"},
    ]
    (qdir / 'session-2026-12-02T09-00-33333333.jsonl').write_text(
        "".join(_json.dumps(r) + "\n" for r in qrecords))
    return home, repo, sid, qid


def test_gemini_dashboard_discovery_titles_projects_and_filtering(tmp_path, monkeypatch):
    from recharge_ai_task import session_catalog
    home, repo, sid, qid = _gemini_fixture(tmp_path, monkeypatch)
    inventory = targets.discover_targets('gemini')
    by_id = {t.id: t for t in inventory.targets}
    assert set(by_id) == {sid, qid}
    assert by_id[sid].title == 'Fix the flaky parser test'
    assert by_id[sid].project_name == 'gemini-repo' and by_id[sid].cwd == str(repo)
    assert by_id[sid].provider == 'gemini' and by_id[sid].kind == 'session'
    assert by_id[qid].task_status == 'Error' and by_id[qid].cwd == str(repo)
    fresh = session_catalog.validate_session(by_id[sid])
    assert fresh.title == by_id[sid].title
    assert session_catalog.quota_profile_matches(by_id[sid])
    assert google_ai.gemini_session_limit_state(by_id[qid].endpoint) == 'quota'
    assert google_ai.gemini_session_limit_state(by_id[sid].endpoint) == 'idle'
    from recharge_ai_task import projects
    loaded = projects.load_projects('gemini').projects
    assert [(p.name, p.roots) for p in loaded] == [('gemini-repo', (str(repo),))]


def test_gemini_home_matches_cli_default_and_override(tmp_path, monkeypatch):
    monkeypatch.setattr(google_ai.Path, 'home', lambda: tmp_path / 'default-home')
    monkeypatch.delenv('GEMINI_CLI_HOME', raising=False)
    assert google_ai.gemini_home() == tmp_path / 'default-home' / '.gemini'
    monkeypatch.setenv('GEMINI_CLI_HOME', str(tmp_path / 'custom-home'))
    assert google_ai.gemini_home() == tmp_path / 'custom-home' / '.gemini'


@pytest.mark.parametrize('indent', [None, 2])
@pytest.mark.parametrize('last_record,expected', [
    ({'type': 'error', 'content': '429 quota exceeded'}, 'quota'),
    ({'type': 'error', 'content': 'Authentication failed'}, 'error'),
    ({'type': 'gemini', 'content': 'Done'}, 'idle'),
])
def test_gemini_legacy_json_limit_state(tmp_path, last_record, expected, indent):
    import json
    path = tmp_path / 'session.json'
    path.write_text(json.dumps({'messages': [
        {'type': 'user', 'content': 'Continue'}, last_record,
    ]}, indent=indent))
    assert google_ai.gemini_session_limit_state(path) == expected


def test_gemini_jsonl_metadata_updates_preserve_quota_state(tmp_path, monkeypatch):
    import datetime
    import json
    from recharge_ai_task import session_catalog
    home, repo, sid, qid = _gemini_fixture(tmp_path, monkeypatch)
    quota_path = next(path for path in home.glob('tmp/*/chats/*.jsonl')
                      if qid in path.read_text())
    with quota_path.open('a') as stream:
        stream.write(json.dumps({'$set': {
            'lastUpdated': '2026-12-10T12:00:00Z', 'summary': 'Recover the migration',
        }}) + '\n')
    quota = next(target for target in session_catalog._read_gemini_sessions(home)
                 if target.id == qid)
    assert quota.task_status == 'Error'
    assert quota.title == 'Recover the migration'
    assert quota.last_active_at == datetime.datetime(2026, 12, 10, 12,
                                                    tzinfo=datetime.timezone.utc).timestamp()
    assert google_ai.gemini_session_limit_state(quota.endpoint) == 'quota'


def _fake_gemini(tmp_path, monkeypatch, *, fail=False):
    import os
    capture = tmp_path / 'gemini-capture.json'
    fake = tmp_path / 'gemini'
    fake.write_text(f'''#!{sys.executable}
import json, os, sys, uuid
args = sys.argv[1:]
open({str(capture)!r}, "w").write(json.dumps({{"args": args, "cwd": os.getcwd(), "stdin": sys.stdin.read()}}))
message = args[args.index("-p") + 1] if "-p" in args else ""
home = os.path.join(os.environ["GEMINI_CLI_HOME"], ".gemini")
def emit(obj):
    print(json.dumps(obj), flush=True)
if "--resume" in args:
    sid = args[args.index("--resume") + 1]
    endpoint = None
    for root, _dirs, files in os.walk(os.path.join(home, "tmp")):
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(root, name)
            with open(path) as fh:
                first = json.loads(fh.readline())
            if first.get("sessionId") == sid:
                endpoint = path
    assert endpoint, "session file not found"
    with open(endpoint, "a") as fh:
        fh.write(json.dumps({{"id": str(uuid.uuid4()), "timestamp": "2026-12-10T12:00:00.000Z", "type": "user", "content": message}}) + "\\n")
else:
    sid = "44444444-2222-3333-4444-555555555555"
    chats = os.path.join(home, "tmp", "gemini-repo", "chats")
    os.makedirs(chats, exist_ok=True)
    endpoint = os.path.join(chats, "session-2026-12-10T12-00-44444444.jsonl")
    with open(endpoint, "w") as fh:
        fh.write(json.dumps({{"sessionId": sid, "kind": "main", "startTime": "2026-12-10T12:00:00.000Z", "lastUpdated": "2026-12-10T12:00:00.000Z"}}) + "\\n")
        fh.write(json.dumps({{"id": str(uuid.uuid4()), "timestamp": "2026-12-10T12:00:00.000Z", "type": "user", "content": message}}) + "\\n")
emit({{"type": "init", "session_id": sid, "model": "gemini-test"}})
emit({{"type": "message", "role": "user", "content": message}})
if {fail!r}:
    emit({{"type": "error", "severity": "error", "message": "429 quota exceeded"}})
    raise SystemExit(1)
emit({{"type": "result", "status": "success"}})
''')
    fake.chmod(0o755)
    AppConfig(gemini_path=str(fake)).save()
    return fake, capture


def test_gemini_headless_delivery_and_creation(tmp_path, monkeypatch):
    import json as _json
    from recharge_ai_task import new_chat, session_delivery
    home, repo, sid, qid = _gemini_fixture(tmp_path, monkeypatch)
    fake, capture = _fake_gemini(tmp_path, monkeypatch)
    target = next(t for t in targets.discover_targets('gemini').targets if t.id == sid)
    detail = session_delivery.continue_session(target, 'Resume the parser work', manual=True, timeout=20)
    assert 'accepted' in detail
    seen = _json.loads(capture.read_text())
    assert seen['args'] == ['--resume', sid, '--output-format', 'stream-json', '-p', 'Resume the parser work']
    assert seen['stdin'] == '' and seen['cwd'] == str(repo)
    assert google_ai.gemini_user_count(target.endpoint) == 2
    args, _env = session_delivery.session_command(target)
    assert args == [str(fake), '--resume', sid]
    assert _env['GEMINI_CLI_HOME'] == str(home.parent)
    allocated = []
    result = new_chat.start_chat(new_chat.NewChatRequest('gemini', str(repo), message='Start fresh work'),
                                 allocated=allocated.append)
    assert result.target is not None and result.target.id == '44444444-2222-3333-4444-555555555555'
    assert [t.id for t in allocated] == [result.target.id]
    assert result.target.cwd == str(repo)


def test_gemini_log_growth_without_new_user_record_does_not_confirm_delivery(tmp_path, monkeypatch):
    from recharge_ai_task import session_delivery
    home, repo, sid, qid = _gemini_fixture(tmp_path, monkeypatch)
    _fake_gemini(tmp_path, monkeypatch)
    target = next(item for item in targets.discover_targets('gemini').targets if item.id == sid)
    monkeypatch.setattr(google_ai, 'gemini_user_count', lambda _: 1)
    with pytest.raises(RuntimeError, match='before prompt acceptance'):
        session_delivery.continue_session(target, 'Not proven persisted', manual=True, timeout=5)


def test_gemini_watch_resumes_only_quota_stopped_and_status_honesty(tmp_path, monkeypatch):
    from recharge_ai_task import provider_monitor
    from recharge_ai_task.followup_queue import add_followup, provider_queue_capability
    from recharge_ai_task.pty_backend import StopEvent
    from recharge_ai_task.target_delivery import DeliveryResult
    home, repo, sid, qid = _gemini_fixture(tmp_path, monkeypatch)
    found = {t.id: t for t in targets.discover_targets('gemini').targets}
    quota_target = found[qid].with_preferences(
        type('S', (), {'send_prompt': True, 'send_goal': False, 'custom_prompt': None,
                       'custom_prompt_once': '', 'prompt_limit': None, 'goal_limit': None})())
    AppConfig(mode='desktop', provider='gemini', desktop_targets=[quota_target.to_dict()],
              recipient_keys=[quota_target.key]).save()
    stop = StopEvent()
    calls = []
    def fake_send_signals(ts, message, **kwargs):
        calls.append(([t.id for t in ts], message))
        stop.set()
        return [DeliveryResult(ts[0], True, 'accepted')]
    monkeypatch.setattr(watch, 'send_signals', fake_send_signals)
    config = watch.WatchConfig(provider='gemini', desktop_targets=(quota_target,),
                               grace_seconds=0, poll_seconds=1, settings_provider=AppConfig.load)
    assert watch.run_desktop_watch(config, stop) == 0
    assert calls == [([qid], AppConfig.load().continue_prompt)]
    status = provider_monitor.provider_status('gemini', targets=[quota_target], config=AppConfig(),
                                              usage={}, installed=True, now=0)
    assert status['terminal_only'] is False and status['windows'] == []
    assert 'No shared quota' in status['availability']
    cap = provider_queue_capability(found[sid])
    assert cap.supported and not cap.supports_goal
    with pytest.raises(ValueError, match='does not support queued Goals'):
        add_followup(found[sid], kind='goal', text='Ship it')
