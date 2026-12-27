"""Local metadata, exact-session acceptance and independent provider recovery."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import pytest

from recharge_ai_task import providers, session_catalog as catalog, session_delivery as delivery
from recharge_ai_task import cli, watch, watch_state, claude, muse, quota, tray_control
from recharge_ai_task.config import AppConfig
from recharge_ai_task.targets import Target, Inventory
from recharge_ai_task.codex_ipc import DeliveryUncertain


def saved(tmp_path, provider, *, session_id=None):
    session_id = session_id or str(uuid.uuid4())
    project = tmp_path / 'project'; project.mkdir(exist_ok=True)
    root = tmp_path / provider
    if provider == 'claude':
        path = root / 'projects' / '-encoded-project' / (session_id + '.jsonl')
        records = [dict(type='user', sessionId=session_id, cwd=str(project),
                        timestamp='2026-11-07T10:00:00Z', message={'content':'Build a useful app'})]
    else:
        path = root / 'sessions' / '2026' / '11' / '07' / session_id / 'session.jsonl'
        base = dict(schema_version=1, stream={'kind':'session','id':session_id}, recorded_at=1794045600000000)
        records = [dict(base, payload_type='runtime.session.metadata',
                        payload={'kind':'metadata','record':{'workspace_root':str(project),'provider_id':'meta'}}),
                   dict(base, payload_type='runtime.session', payload={'event':{'kind':'started','prompt':'Build a useful app'}})]
    path.parent.mkdir(parents=True)
    path.write_text(''.join(json.dumps(record)+'\n' for record in records))
    return catalog.read_session(path, provider, root)


@pytest.mark.parametrize('provider', ['claude','muse'])
def test_real_log_shapes_metadata_identity_and_partial_last_record(tmp_path, monkeypatch, provider):
    target = saved(tmp_path, provider)
    assert target.title == 'Build a useful app'
    assert target.last_active_at > 0 and target.task_status == 'Saved'
    assert target.signal_actions(True) == (True, False)
    path = Path(target.endpoint)
    with path.open('a') as stream:stream.write('{partial')
    if provider == 'claude':monkeypatch.setenv('CLAUDE_CONFIG_DIR', target.instance)
    else:monkeypatch.setenv('XDG_DATA_HOME', str(Path(target.instance).parent))
    # The fixture root for Muse is <data>/muse, like the native CLI.
    if provider == 'muse':
        assert Path(target.instance).name == 'muse'
    inventory = catalog.discover_sessions(provider)
    assert [t.key for t in inventory.targets] == [target.key]
    assert catalog.validate_session(target).title == target.title


def test_metadata_refresh_uses_rename_and_never_includes_sidechains(tmp_path, monkeypatch):
    target = saved(tmp_path, 'claude'); path = Path(target.endpoint)
    with path.open('a') as stream:
        stream.write(json.dumps(dict(type='custom-title', sessionId=target.id,customTitle='Renamed chat'))+'\n')
        stream.write(json.dumps(dict(type='user',sessionId=target.id,isSidechain=True,cwd='/wrong',message={'content':'Subagent'}))+'\n')
    assert catalog.read_session(path,'claude',Path(target.instance)).title == 'Renamed chat'
    assert catalog.validate_session(target).cwd == target.cwd
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', target.instance)
    hidden=path.parent/'subagents';hidden.mkdir()
    (hidden/(str(uuid.uuid4())+'.jsonl')).write_text(path.read_text())
    assert len(catalog.discover_sessions('claude').targets)==1


def test_untrusted_symlinks_and_changed_project_are_not_continued(tmp_path, monkeypatch):
    target=saved(tmp_path,'claude');path=Path(target.endpoint)
    monkeypatch.setenv('CLAUDE_CONFIG_DIR',target.instance)
    link=path.with_name(str(uuid.uuid4())+'.jsonl');link.symlink_to(path)
    assert len(catalog.discover_sessions('claude').targets)==1
    with pytest.raises(ValueError):catalog.validate_session(replace(target,endpoint=str(link)))
    with pytest.raises(ValueError):catalog.validate_session(replace(target,cwd='/wrong'))


def test_large_tool_logs_do_not_require_scanning_whole_transcript(tmp_path):
    target=saved(tmp_path,'claude');path=Path(target.endpoint)
    with path.open('a') as stream:
        stream.write(json.dumps({'type':'tool','data':'x'*1_000_000})+'\n')
        stream.write(json.dumps({'type':'custom-title','customTitle':'Latest name'})+'\n')
    assert catalog.read_session(path,'claude',target.instance).title=='Latest name'


@pytest.fixture
def no_google_installation(tmp_path, monkeypatch):
    """Keep machine-local Google profiles and launchers out of detection fixtures."""
    from recharge_ai_task import google_ai
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'home')
    def missing(*_):
        raise FileNotFoundError('not installed in fixture')
    monkeypatch.setattr(google_ai, 'discover_google_cli', missing)


def test_installed_detection_includes_native_apps_and_local_data(tmp_path, monkeypatch, no_google_installation):
    monkeypatch.setattr(providers,'codex_home',lambda:tmp_path/'codex')
    monkeypatch.setattr(claude,'claude_home',lambda:tmp_path/'claude')
    monkeypatch.setattr(catalog,'muse_home',lambda:tmp_path/'muse')
    (tmp_path/'muse').mkdir()
    def missing(*_):raise FileNotFoundError('not installed')
    monkeypatch.setattr(quota,'discover_codex',missing)
    monkeypatch.setattr(claude,'discover_claude',missing)
    monkeypatch.setattr(muse,'discover_muse',missing)
    from recharge_ai_task import opencode
    monkeypatch.setattr(opencode,'discover_opencode',missing)
    monkeypatch.setenv('XDG_DATA_HOME',str(tmp_path/'data'))
    monkeypatch.setattr(providers,'discover_windows',lambda p:[Target('window','42','Claude',provider=p)] if p=='claude' else [])
    assert providers.installed_providers()=={'claude':None,'muse':None}
    monkeypatch.setattr(muse,'discover_muse',lambda *_:'/native/muse')
    assert providers.installed_providers()['muse']=='/native/muse'


def test_discovery_aggregates_providers_and_isolates_one_failure(monkeypatch):
    monkeypatch.setattr(providers,'installed_providers',lambda:{p:p for p in ('codex','claude','muse')})
    def discover(provider):
        if provider=='claude':raise PermissionError('fixture inaccessible')
        t=Target('session','same','Same',provider=provider)
        return Inventory([t,t])
    monkeypatch.setattr(providers,'discover_targets',discover)
    inventory=providers.discover_all_targets()
    assert inventory.providers==('codex','claude','muse')
    assert {t.provider for t in inventory.targets}=={'codex','muse'}
    assert len(inventory.targets)==2 and 'Claude' in inventory.warnings[0]


def test_filter_and_terminal_default_do_not_change_recipients_or_watch_identity(tmp_path):
    targets=[saved(tmp_path,p) for p in ('claude','muse')]
    config=AppConfig(desktop_targets=[t.to_dict() for t in targets]);config.save()
    before=(watch_state.state_path(config),tray_control.watch_settings(config))
    config.provider='muse';config.chat_provider_filter='claude';config.save()
    loaded=AppConfig.load()
    assert {t.provider for t in loaded.targets()}=={'claude','muse'}
    assert before==(watch_state.state_path(loaded),tray_control.watch_settings(loaded))
    assert loaded.chat_provider_filter=='claude'


@pytest.mark.parametrize('provider', ['claude','muse'])
def test_resume_command_keeps_exact_identity_profile_and_default_permissions(tmp_path, monkeypatch, provider):
    target=saved(tmp_path,provider)
    module=claude if provider=='claude' else muse
    monkeypatch.setattr(module,'discover_'+provider,lambda _:'/native/'+provider)
    AppConfig(provider='codex',claude_args=['--dangerously-skip-permissions','--resume','wrong'],muse_args=['--yolo']).save()
    args,env=delivery.session_command(target,message='Continue')
    assert args[0]=='/native/'+provider and target.id in args and args[-1]=='Continue'
    assert not any(arg in args for arg in ('--yolo','--dangerously-skip-permissions','wrong'))
    assert env['CLAUDE_CONFIG_DIR' if provider=='claude' else 'XDG_DATA_HOME']==(target.instance if provider=='claude' else str(Path(target.instance).parent))
    opened,_=delivery.session_command(target)
    assert opened==(['/native/claude','--resume',target.id] if provider=='claude' else ['/native/muse','resume',target.id])


@pytest.mark.parametrize('provider', ['claude','muse'])
@pytest.mark.parametrize('response', ['accepted','wrong_id','initialization_only','failed'])
def test_delivery_requires_native_prompt_acceptance(tmp_path, monkeypatch, provider, response):
    target=saved(tmp_path,provider)
    native=tmp_path/'native.py'
    ready=tmp_path/'ready'
    record=({'type':'result','session_id':target.id,'is_error':False} if provider=='claude' else
            {'stream':{'kind':'session','id':target.id},'payload_type':'turn.input.user','payload':{'prompt':'Continue'}})
    if response=='wrong_id':
        if provider=='claude':record['session_id']='wrong'
        else:record['stream']['id']='wrong'
    if response=='initialization_only':record={'type':'system','subtype':'init','session_id':target.id}
    if response=='failed':
        native.write_text('raise SystemExit(1)\n',encoding='utf-8')
    else:
        ready_tmp=str(ready)+'.tmp'
        native.write_text(
            'import os,time\n'
            f'print({json.dumps(record)!r},flush=True)\n'
            f'with open({ready_tmp!r},"w",encoding="utf-8") as f:\n'
            '    f.write("ready")\n'
            '    f.flush()\n'
            '    os.fsync(f.fileno())\n'
            f'os.replace({ready_tmp!r},{str(ready)!r})\n'
            'time.sleep(5)\n',
            encoding='utf-8',
        )
    captured={}
    real_wait=delivery._wait_acceptance
    def wait_and_track(t,msg,process,filename,before,timeout):
        captured['process']=process
        captured['log']=Path(filename)
        if response in ('wrong_id','initialization_only'):
            deadline=time.monotonic()+5
            while not ready.exists() and process.poll() is None and time.monotonic()<deadline:
                time.sleep(0.01)
            assert ready.exists(), f'Stub subprocess did not write output before deadline (returncode={process.poll()})'
        return real_wait(t,msg,process,filename,before,timeout)
    monkeypatch.setattr(delivery,'_wait_acceptance',wait_and_track)
    monkeypatch.setattr(delivery,'session_command',lambda *_args,**kw:([sys.executable,str(native)],os.environ.copy()))
    monkeypatch.setattr(delivery,'active_session',lambda _:False)
    try:
        if response=='accepted':
            assert 'accepted' in delivery.continue_session(target,'Continue',timeout=5)
        elif response=='failed':
            with pytest.raises(RuntimeError,match='exited'):
                delivery.continue_session(target,'Continue',timeout=5)
        else:
            with pytest.raises(DeliveryUncertain):
                delivery.continue_session(target,'Continue',timeout=0.2)
            assert json.dumps(record) in captured['log'].read_text(encoding='utf-8')
    finally:
        process=captured.get('process')
        if process is not None:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def test_claude_initialization_is_only_accepted_after_exact_transcript_turn(tmp_path,monkeypatch):
    target=saved(tmp_path,'claude');native=tmp_path/'native.py'
    native.write_text('import json\nwith open('+repr(target.endpoint)+',"a") as f:f.write(json.dumps('+repr({'type':'user','sessionId':target.id,'message':{'content':'Continue'}})+')+"\\n")\n')
    monkeypatch.setattr(delivery,'session_command',lambda *_args,**kw:([sys.executable,str(native)],os.environ.copy()))
    monkeypatch.setattr(delivery,'active_session',lambda _:False)
    assert 'accepted' in delivery.continue_session(target,'Continue')


def test_active_session_guard_and_cross_process_lock(tmp_path,monkeypatch):
    target=saved(tmp_path,'claude')
    monkeypatch.setattr(delivery,'active_session',lambda _:True)
    monkeypatch.setattr(delivery,'session_command',lambda *a,**k:pytest.fail('Launched active chat'))
    with pytest.raises(RuntimeError,match='live session'):delivery.continue_session(target,'Continue')
    directory=tmp_path/'locks';directory.mkdir()
    descriptor=delivery._claim_session(target,directory)
    try:
        with pytest.raises(RuntimeError,match='another worker'):delivery._claim_session(target,directory)
    finally:
        import os
        os.close(descriptor)


def test_cli_defaults_all_and_explicit_filter_preserves_other_recipients(monkeypatch,capsys):
    targets=[Target('session','same','Same',provider=p,send_prompt=True,send_goal=False) for p in ('claude','muse')]
    monkeypatch.setattr(providers,'discover_all_targets',lambda:Inventory(targets))
    from recharge_ai_task import targets as target_module
    monkeypatch.setattr(target_module,'discover_targets',lambda p:Inventory([t for t in targets if t.provider==p]))
    AppConfig(desktop_targets=[t.to_dict() for t in targets]).save()
    assert cli.main(['targets','--json'])==0
    assert len(json.loads(capsys.readouterr().out)['targets'])==2
    with pytest.raises(SystemExit):cli.main(['targets','--select','same'])
    assert cli.main(['targets','--select',targets[1].key])==0
    assert [t.provider for t in AppConfig.load().targets()]==['muse']
    assert cli.main(['targets','--provider','claude','--select','same'])==0
    assert {t.provider for t in AppConfig.load().targets()}=={'claude','muse'}
    assert AppConfig.load().provider=='codex'


def test_mixed_watch_runs_independent_cycles_and_restores_each_provider(monkeypatch,tmp_path):
    stop=watch.StopEvent();state=watch.WatchState();entered=[];lock=threading.Lock()
    original=watch.run_desktop_watch
    def child(config,event):
        with lock:entered.append(config.provider)
        assert {t.provider for t in config.desktop_targets}=={config.provider}
        config.state.delivered.add(config.provider+'-accepted')
        config.state.progress={'phase':'quota_unavailable' if config.provider=='claude' else 'monitoring',
            'quota_error':'login required' if config.provider=='claude' else '',
            'selected_recipients':1,'selected_messages':1,'next_check_at':time.time()+30}
        config.checkpoint(config.state)
        while not event.is_set():event.wait(.01)
        return 0
    def dispatch(config,event=None):
        return original(config,event) if config.provider=='all' else child(config,event)
    monkeypatch.setattr(watch,'run_desktop_watch',dispatch)
    selected=tuple(Target('session',p,p,provider=p) for p in ('codex','claude','muse'))
    path=tmp_path/'state.json'
    saved=0
    def save_checkpoint(s):
        nonlocal saved
        watch_state.save(path,s)
        saved+=1
    config=watch.WatchConfig(provider='all',desktop_targets=selected,state=state,checkpoint=save_checkpoint)
    thread=threading.Thread(target=lambda:dispatch(config,stop));thread.start()
    try:
        deadline=time.monotonic()+3
        while (len(state.provider_states)<3 or saved<3) and time.monotonic()<deadline:time.sleep(.01)
        assert set(entered)=={'codex','claude','muse'}
        assert state.progress['selected_recipients']==3
        assert state.progress['providers']['claude']['quota_error']=='login required'
        restored=watch_state.load(path)
        assert set(restored.provider_states)==set(entered)
        for p in entered:assert watch_state.from_dict(restored.provider_states[p]).delivered=={p+'-accepted'}
        stop.wake()
    finally:
        stop.set();thread.join(3)
        assert not thread.is_alive()


def test_single_watch_uses_recipient_provider_not_default_terminal(monkeypatch):
    original=watch.run_desktop_watch;seen=[]
    def dispatch(config,event=None):
        if config.provider!='all':seen.append(config.provider);return 0
        return original(config,event)
    monkeypatch.setattr(watch,'run_desktop_watch',dispatch)
    dispatch(watch.WatchConfig(provider='all',desktop_targets=(Target('session','id','Muse',provider='muse'),)))
    assert seen==['muse']


def test_automatic_start_guard_reaches_each_provider_and_survives_checkpoint(monkeypatch, tmp_path):
    original = watch.run_desktop_watch
    seen = {}
    state = watch.WatchState(awaiting_initial_block=True, provider_states={
        'codex':watch_state.to_dict(watch.WatchState(awaiting_initial_block=True, pending=True))})
    def dispatch(config, event=None):
        if config.provider == 'all':
            return original(config, event)
        seen[config.provider] = config.state.awaiting_initial_block
        config.checkpoint(config.state)
        return 0
    monkeypatch.setattr(watch, 'run_desktop_watch', dispatch)
    selected = tuple(Target('session', p, p, provider=p) for p in ('codex','claude','muse'))
    path = tmp_path / 'automatic-start.json'
    assert dispatch(watch.WatchConfig(provider='all', desktop_targets=selected, state=state,
        checkpoint=lambda current:watch_state.save(path, current))) == 0
    assert seen == {'codex':True, 'claude':True, 'muse':True}
    restored = watch_state.load(path)
    assert all(watch_state.from_dict(child).awaiting_initial_block for child in restored.provider_states.values())


def test_real_mixed_watch_recovers_codex_and_muse_while_claude_login_fails(monkeypatch):
    available=quota.Quota('test',quota.RateWindow(20,300,int(time.time()+100)),None,False)
    blocked=replace(available,primary=replace(available.primary,used_percent=100),rate_limit_reached=True)
    counters={'codex':0,'muse':0};sent=[];validated=[];stop=watch.StopEvent();state=watch.WatchState()
    def fetch(provider):
        counters[provider]+=1
        return blocked if counters[provider]==1 else available
    monkeypatch.setattr(watch,'discover_codex',lambda _:'fixture')
    monkeypatch.setattr(watch,'fetch_quota',lambda _:fetch('codex'))
    monkeypatch.setattr(muse,'fetch_muse_quota',lambda _:fetch('muse'))
    monkeypatch.setattr(claude,'fetch_claude_quota',lambda:(_ for _ in ()).throw(RuntimeError('login missing')))
    from recharge_ai_task.target_delivery import DeliveryResult
    def send(targets,*args,**kwargs):
        sent.extend(targets)
        if len(sent)==2:stop.set()
        return [DeliveryResult(t,True,'accepted',completed_actions=('prompt',)) for t in targets]
    monkeypatch.setattr(watch,'send_signals',send)
    targets=tuple(Target('thread' if p=='codex' else 'session',p,p,provider=p,instance=str(catalog.muse_home()) if p=='muse' else '',send_prompt=True,send_goal=False, custom_prompt='Selected', prompt_limit=3) for p in ('codex','claude','muse'))
    def validate(target):
        assert target.provider == 'muse' and target.key == targets[2].key
        validated.append(target.key)
        return replace(target, task_status='Idle', custom_prompt=None, prompt_limit=None)
    monkeypatch.setattr(catalog, 'validate_session', validate)
    AppConfig(desktop_targets=[t.to_dict() for t in targets]).save()
    timer=threading.Timer(5,stop.set);timer.start()
    try:
        assert watch.run_desktop_watch(watch.WatchConfig(provider='all',desktop_targets=targets,state=state,poll_seconds=1,grace_seconds=0),stop)==0
        assert sorted(t.provider for t in sent)==['codex','muse']
        assert validated == [targets[2].key]
        assert all(t.custom_prompt == 'Selected' and t.prompt_limit == 3 for t in sent)
        assert state.progress['providers']['claude']['quota_error']=='login missing'
        assert all(state.provider_states[p]['delivered'] for p in ('codex','muse'))
    finally:timer.cancel()


def test_nested_checkpoint_recovers_provider_identity_and_no_duplicate_send(tmp_path, monkeypatch):
    from recharge_ai_task import activity
    events=[]
    monkeypatch.setattr(activity,"record",lambda target,*args:events.append((target,args)))
    target=saved(tmp_path,'muse')
    child=watch.WatchState(in_flight=(target.key,target.title,target.project_name),pending=True)
    parent=watch.WatchState(provider_states={'muse':watch_state.to_dict(child)})
    path=tmp_path/'nested.json';watch_state.save(path,parent)
    restored=watch_state.from_dict(watch_state.load(path).provider_states['muse'])
    assert target.key in restored.delivered and restored.in_flight is None
    assert events[-1][0].key==target.key and events[-1][1][2]=='uncertain'


def test_unavailable_display_does_not_hide_installed_cli_data(tmp_path,monkeypatch,no_google_installation):
    monkeypatch.setattr(providers,'codex_home',lambda:tmp_path/'codex')
    monkeypatch.setattr(claude,'claude_home',lambda:tmp_path/'claude')
    monkeypatch.setattr(catalog,'muse_home',lambda:tmp_path/'muse')
    (tmp_path/'muse').mkdir()
    def missing(*_):raise FileNotFoundError('missing')
    monkeypatch.setattr(quota,'discover_codex',missing)
    monkeypatch.setattr(claude,'discover_claude',missing)
    monkeypatch.setattr(muse,'discover_muse',missing)
    from recharge_ai_task import opencode
    monkeypatch.setattr(opencode,'discover_opencode',missing)
    monkeypatch.setenv('XDG_DATA_HOME',str(tmp_path/'data'))
    monkeypatch.setattr(providers,'discover_windows',lambda *_:(_ for _ in ()).throw(RuntimeError('No display')))
    assert providers.installed_providers()=={'muse':None}


def test_child_checkpoint_is_an_independent_snapshot():
    child=watch.WatchState(completed_actions={'chat':['prompt']},previous_windows={'weekly':[99,42]})
    snapshot=watch_state.to_dict(child)
    child.completed_actions['other']=['goal'];child.previous_windows['weekly'][0]=0
    assert snapshot['completed_actions']=={'chat':['prompt']}
    assert snapshot['previous_windows']=={'weekly':[99,42]}


def test_automatic_recovery_never_uses_another_profiles_quota(tmp_path,monkeypatch):
    target=saved(tmp_path,'muse')
    monkeypatch.setattr(catalog,'muse_home',lambda:tmp_path/'another-account'/'muse')
    monkeypatch.setattr(muse,'fetch_muse_quota',lambda _:quota.Quota('test',quota.RateWindow(20,300,int(time.time()+60)),None,False))
    monkeypatch.setattr(watch,'send_signals',lambda *a,**kw:pytest.fail('Sent against the wrong account quota'))
    class Stop(watch.StopEvent):
        def wait(self,seconds):self.set();return True
    state=watch.WatchState(pending=True,startup_checked=True)
    watch.run_desktop_watch(watch.WatchConfig(provider='muse',desktop_targets=(replace(target,send_prompt=True,send_goal=False),),state=state),Stop())
    assert target.key in state.delivered
    from recharge_ai_task.activity import ActivityLog
    assert 'quota was not checked' in ActivityLog().read()[-1]['detail']


@pytest.mark.parametrize('name,args,other_user,same_project,active',[
    ('claude',['claude','--resume','selected'],False,False,True),
    ('claude',['claude','--resume','another'],False,True,False),
    ('claude',['claude'],False,True,True),
    ('claude',['claude'],False,False,False),
    ('claude',['claude','--resume','selected'],True,True,False),
    ('claude',['claude','--version'],False,True,False),
    ('muse',['muse','resume','selected'],False,True,False),
])
def test_active_owner_detection_respects_provider_user_session_and_project(tmp_path,monkeypatch,name,args,other_user,same_project,active):
    from types import SimpleNamespace
    target=Target('session','selected','Selected',provider='claude',cwd=str(tmp_path/'project'))
    process=SimpleNamespace(info={'name':name},username=lambda:'other' if other_user else 'fixture-user',
        cmdline=lambda:args,cwd=lambda:target.cwd if same_project else str(tmp_path/'another-project'))
    monkeypatch.setattr(delivery.psutil,'Process',lambda:SimpleNamespace(username=lambda:'fixture-user'))
    monkeypatch.setattr(delivery.psutil,'process_iter',lambda *_:[process])
    assert delivery.active_session(target) is active


def test_claude_v2_metadata_xml_skip_timestamps_index_and_live_status(tmp_path, monkeypatch):
    from types import SimpleNamespace
    project = tmp_path / 'my-repo'
    project.mkdir()
    root = tmp_path / 'claude'
    sid = str(uuid.uuid4())
    proj_dir = root / 'projects' / '-encoded'
    proj_dir.mkdir(parents=True)
    path = proj_dir / f'{sid}.jsonl'
    # First user messages are XML wrappers with isMeta=None; timestamps are out of order;
    # explicit custom-title must beat a later auto ai-title/summary.
    records = [
        dict(type='user', sessionId=sid, cwd=str(project), timestamp='2026-10-16T01:21:26.157Z',
             message={'content': '<command-name>/exit</command-name>'}),
        dict(type='user', sessionId=sid, cwd=str(project), timestamp='2026-10-16T01:21:26.141Z',
             message={'content': '<local-command-stdout>(no content)</local-command-stdout>'}),
        dict(type='user', sessionId=sid, cwd=str(project), timestamp='2026-10-16T01:21:20.000Z',
             message={'content': [{'type': 'text', 'text': 'Real first prompt'}]}),
        dict(type='custom-title', sessionId=sid, customTitle='My Explicit Title'),
        dict(type='ai-title', sessionId=sid, aiTitle='Auto Generated Title'),
    ]
    path.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(root))

    # Live session file under sessions/<pid>.json marks open status when PID is a same-user claude process.
    (root / 'sessions').mkdir(parents=True)
    (root / 'sessions' / '4242.json').write_text(json.dumps({'pid': 4242, 'sessionId': sid, 'cwd': str(project)}), encoding='utf-8')
    import psutil
    monkeypatch.setattr(psutil, 'Process', lambda pid=None: SimpleNamespace(
        username=lambda: 'fixture-user', name=lambda: 'claude'))

    inv = catalog.discover_sessions('claude')
    assert len(inv.targets) == 1
    target = inv.targets[0]
    assert target.title == 'My Explicit Title'
    assert target.status == 'Open in Claude Code'
    # Out-of-order later record (01:21:26.141Z) must not overwrite newer 01:21:26.157Z.
    assert target.last_active_at == pytest.approx(catalog._timestamp('2026-10-16T01:21:26.157Z'), abs=0.001)

    # Without explicit custom-title, ai-title wins over prompt; XML-only transcript falls back to sessions-index.json.
    sid2 = str(uuid.uuid4())
    path2 = proj_dir / f'{sid2}.jsonl'
    path2.write_text(json.dumps(dict(type='user', sessionId=sid2,
                                     message={'content': '<command-name>/status</command-name>'})) + '\n', encoding='utf-8')
    (proj_dir / 'sessions-index.json').write_text(json.dumps({'entries': [
        {'sessionId': sid2, 'summary': 'Indexed Summary', 'projectPath': str(project), 'modified': '2026-10-17T00:00:00Z'},
    ]}), encoding='utf-8')
    inv2 = catalog.discover_sessions('claude')
    by_id = {t.id: t for t in inv2.targets}
    assert by_id[sid2].title == 'Indexed Summary'
    assert by_id[sid2].cwd == str(project)


def test_claude_delivery_assistant_acceptance_list_content_errors_and_active_subcommands(tmp_path, monkeypatch):
    from types import SimpleNamespace
    target = saved(tmp_path, 'claude')
    monkeypatch.setattr(delivery, 'active_session', lambda _: False)

    # 1. Assistant stream event confirms acceptance before turn completion.
    stream_ok = tmp_path / 'claude_assistant.py'
    stream_ok.write_text(
        'import json, time\n'
        f'print(json.dumps({{"type": "assistant", "session_id": {target.id!r}, "message": {{"content": []}}}}), flush=True)\n'
        'time.sleep(0.3)\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(delivery, 'session_command', lambda *_a, **_kw: ([sys.executable, str(stream_ok)], os.environ.copy()))
    assert 'accepted' in delivery.continue_session(target, 'Continue', timeout=2)
    deadline = time.monotonic() + 3
    while target.key in delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)

    # 2. List-formatted user content block in transcript JSONL confirms acceptance.
    list_ok = tmp_path / 'claude_list.py'
    list_ok.write_text(
        'import json\n'
        f'with open({target.endpoint!r}, "a", encoding="utf-8") as f:\n'
        f'    f.write(json.dumps({{"type": "user", "sessionId": {target.id!r}, "message": {{"content": [{{"type": "text", "text": "Continue list"}}]}}}}) + "\\n")\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(delivery, 'session_command', lambda *_a, **_kw: ([sys.executable, str(list_ok)], os.environ.copy()))
    assert 'accepted' in delivery.continue_session(target, 'Continue list', timeout=2)
    deadline = time.monotonic() + 3
    while target.key in delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)

    # 3. is_error result surfaces Claude's error message clearly.
    err_proc = tmp_path / 'claude_err.py'
    err_proc.write_text(
        'import json\n'
        f'print(json.dumps({{"type": "result", "session_id": {target.id!r}, "is_error": True, "result": "Session locked"}}), flush=True)\n'
        'raise SystemExit(1)\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(delivery, 'session_command', lambda *_a, **_kw: ([sys.executable, str(err_proc)], os.environ.copy()))
    with pytest.raises(RuntimeError, match='Session locked'):
        delivery.continue_session(target, 'Continue err', timeout=2)
    deadline = time.monotonic() + 3
    while target.key in delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)

    # 4. active_session() handles = syntax, ignores non-session subcommands, and reads sessions/<pid>.json.
    monkeypatch.setattr(delivery, 'active_session', delivery.active_session)
    monkeypatch.undo()
    (Path(target.instance) / 'sessions').mkdir(parents=True, exist_ok=True)
    (Path(target.instance) / 'sessions' / '9001.json').write_text(json.dumps({'pid': 9001, 'sessionId': 'other-chat'}), encoding='utf-8')
    (Path(target.instance) / 'sessions' / '9002.json').write_text(json.dumps({'pid': 9002, 'sessionId': target.id}), encoding='utf-8')
    monkeypatch.setattr(delivery.psutil, 'Process', lambda: SimpleNamespace(username=lambda: 'u'))

    daemon = SimpleNamespace(pid=100, info={'name': 'claude'}, username=lambda: 'u', cmdline=lambda: ['claude', 'daemon'], cwd=lambda: target.cwd)
    other_pid = SimpleNamespace(pid=9001, info={'name': 'claude'}, username=lambda: 'u', cmdline=lambda: ['claude'], cwd=lambda: target.cwd)
    same_eq = SimpleNamespace(pid=101, info={'name': 'claude'}, username=lambda: 'u', cmdline=lambda: ['claude', f'--resume={target.id}'], cwd=lambda: str(tmp_path))
    same_pid = SimpleNamespace(pid=9002, info={'name': 'claude'}, username=lambda: 'u', cmdline=lambda: ['claude'], cwd=lambda: str(tmp_path))

    monkeypatch.setattr(delivery.psutil, 'process_iter', lambda *_: [daemon, other_pid])
    assert delivery.active_session(target) is False
    monkeypatch.setattr(delivery.psutil, 'process_iter', lambda *_: [same_eq])
    assert delivery.active_session(target) is True
    monkeypatch.setattr(delivery.psutil, 'process_iter', lambda *_: [same_pid])
    assert delivery.active_session(target) is True


def test_muse_v1425_session_index_filtering_renames_subcommands_and_errors(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    main_target = saved(tmp_path, 'muse')
    sub_target = saved(tmp_path, 'muse')
    deleted_target = saved(tmp_path, 'muse')
    muse_root = Path(main_target.instance)
    monkeypatch.setenv('XDG_DATA_HOME', str(muse_root.parent))

    with sqlite3.connect(muse_root / 'session-index.db') as db:
        db.execute("""CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY, workspace_root TEXT, title TEXT, effective_long_title TEXT,
            session_name TEXT, logged_session_name TEXT, first_user_prompt TEXT,
            updated_at_us INTEGER, msp_updated_at_us INTEGER, msp_last_activity_at_us INTEGER,
            status TEXT, msp_kind TEXT, msp_parent_session_id TEXT)""")
        db.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            (main_target.id, main_target.cwd, 'Short', 'Long Effective Title', 'Renamed In Index', '',
             'Build a useful app', 1794045700000000, 1794045800000000, 1794045900000000, 'active', 'primary', None),
            (sub_target.id, sub_target.cwd, 'Child', '', '', '', 'Subtask',
             1794045700000000, 1794045700000000, 1794045700000000, 'active', 'subagent', main_target.id),
            (deleted_target.id, deleted_target.cwd, 'Deleted', '', '', '', 'Old',
             1794045700000000, 1794045700000000, 1794045700000000, 'deleted', 'primary', None),
        ])

    inv = catalog.discover_sessions('muse')
    assert [t.id for t in inv.targets] == [main_target.id]
    discovered = inv.targets[0]
    assert discovered.title == 'Renamed In Index'
    assert discovered.last_active_at == pytest.approx(1794045900.0, abs=0.001)
    assert catalog.validate_session(discovered).title == 'Renamed In Index'

    # Muse 1.4.25 non-session subcommands never falsely block delivery, while --session-id=<id> does.
    monkeypatch.setattr(delivery.psutil, 'Process', lambda: SimpleNamespace(username=lambda: 'u'))
    non_session = [
        SimpleNamespace(pid=1, info={'name': 'muse'}, username=lambda: 'u', cmdline=lambda: ['muse', 'sessions', 'list'], cwd=lambda: discovered.cwd),
        SimpleNamespace(pid=2, info={'name': 'muse'}, username=lambda: 'u', cmdline=lambda: ['muse', 'mcp', 'status'], cwd=lambda: discovered.cwd),
        SimpleNamespace(pid=3, info={'name': 'muse'}, username=lambda: 'u', cmdline=lambda: ['muse', 'exec', f'--session-id={sub_target.id}'], cwd=lambda: discovered.cwd),
    ]
    monkeypatch.setattr(delivery.psutil, 'process_iter', lambda *_: non_session)
    assert delivery.active_session(discovered) is False
    same_eq = SimpleNamespace(pid=4, info={'name': 'muse'}, username=lambda: 'u',
                              cmdline=lambda: ['muse', 'exec', f'--session-id={discovered.id}', '--json', 'hi'], cwd=lambda: str(tmp_path))
    monkeypatch.setattr(delivery.psutil, 'process_iter', lambda *_: [same_eq])
    assert delivery.active_session(discovered) is True

    # Muse JSON failure events surface specific error details on early exit.
    err_proc = tmp_path / 'muse_err.py'
    err_proc.write_text(
        'import json\n'
        f'print(json.dumps({{"stream": {{"kind": "session", "id": {discovered.id!r}}}, "payload_type": "run.lifecycle.failed", "payload": {{"error": "Allowance exhausted"}}}}), flush=True)\n'
        'raise SystemExit(1)\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(delivery, 'active_session', lambda _: False)
    monkeypatch.setattr(delivery, 'session_command', lambda *_a, **_kw: ([sys.executable, str(err_proc)], os.environ.copy()))
    with pytest.raises(RuntimeError, match='Allowance exhausted'):
        delivery.continue_session(discovered, 'Continue muse', timeout=2)
    deadline = time.monotonic() + 3
    while discovered.key in delivery._jobs and time.monotonic() < deadline:
        time.sleep(0.05)


def test_multi_profile_codex_watch_isolates_quota_recovery(tmp_path, monkeypatch):
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(profile_a))

    target_a = Target("thread", "chat-a", "Chat A", provider="codex", instance=str(profile_a), send_prompt=True, send_goal=False)
    target_b = Target("thread", "chat-b", "Chat B", provider="codex", instance=str(profile_b), send_prompt=True, send_goal=False)
    AppConfig(desktop_targets=[target_a.to_dict(), target_b.to_dict()]).save()

    blocked = quota.Quota("test", quota.RateWindow(100, 300, int(time.time() + 100)), None, True)
    available = quota.Quota("test", quota.RateWindow(10, 300, int(time.time() + 100)), None, False)
    seen_homes = []
    counts = {}
    sent = []
    stop = watch.StopEvent()
    state = watch.WatchState()
    lock = threading.Lock()

    def fake_fetch(_codex, timeout=15, codex_home=None):
        norm = quota.normalize_profile_path(codex_home)
        with lock:
            seen_homes.append(norm)
            counts[norm] = counts.get(norm, 0) + 1
            n = counts[norm]
        if norm == quota.normalize_profile_path(profile_a):
            return blocked if n == 1 else available
        return blocked

    from recharge_ai_task.target_delivery import DeliveryResult

    def fake_send(targets, *args, **kwargs):
        with lock:
            sent.extend(t.id for t in targets)
            stop.set()
        return [DeliveryResult(t, True, "accepted", completed_actions=("prompt",)) for t in targets]

    monkeypatch.setattr(watch, "discover_codex", lambda _path=None: "codex")
    monkeypatch.setattr(watch, "fetch_quota", fake_fetch)
    monkeypatch.setattr(watch, "send_signals", fake_send)

    timer = threading.Timer(5, stop.set)
    timer.start()
    try:
        cfg = watch.WatchConfig(
            provider="all",
            desktop_targets=(target_a, target_b),
            state=state,
            poll_seconds=1,
            grace_seconds=0,
        )
        assert watch.run_desktop_watch(cfg, stop) == 0
    finally:
        timer.cancel()

    assert sent == ["chat-a"]
    assert set(seen_homes) == {quota.normalize_profile_path(profile_a), quota.normalize_profile_path(profile_b)}
    assert len(state.provider_states) == 2
    assert "codex" not in state.provider_states
    key_a = watch._codex_profile_worker_key(quota.normalize_profile_path(profile_a))
    key_b = watch._codex_profile_worker_key(quota.normalize_profile_path(profile_b))
    assert state.provider_states[key_a]["delivered"] == [target_a.key]
    assert state.provider_states[key_b]["delivered"] == []
