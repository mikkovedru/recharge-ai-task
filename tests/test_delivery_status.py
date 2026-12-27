"""Read the loaded chat's actual state before any automatic signal."""
from contextlib import contextmanager
from dataclasses import replace

import pytest
from recharge_ai_task import target_delivery as delivery, delivery_status
from recharge_ai_task.activity import ActivityLog
from recharge_ai_task.delivery_policy import UsageLedger
from recharge_ai_task.targets import Target

TARGET=Target('thread','chosen','Chat',instance='/profile',endpoint='/profile/ipc/ipc.sock',deeplink='codex://threads/chosen',send_prompt=True,send_goal=False)


def install(monkeypatch, frames, *, error=None):
    sequence=iter(frames);last=frames[-1] if frames else None
    calls=[]
    class Desktop:
        def owner(self, identity): assert identity=='chosen';return 'owner'
        def status_snapshot(self, identity, owner):
            value=next(sequence,last)
            calls.append(('status',value))
            if isinstance(value,Exception):raise value
            return value
        def send(self,*args):calls.append(('send',args))
        def steer(self,*args):calls.append(('steer',args))
    desktop=Desktop()
    @contextmanager
    def connect(target):yield desktop
    monkeypatch.setattr(delivery,'_desktop_connection',connect)
    def opened(target):
        calls.append(('load',target.id))
        if error:raise error
    monkeypatch.setattr(delivery,'open_target',opened)
    monkeypatch.setattr(delivery_status,'LOAD_SECONDS',0)
    return calls


def state(task='idle',goal=None,available=True):
    return dict(task=None if task is None else {'type':task},goal=goal,goal_available=available)


def test_null_owner_goal_snapshot_preserves_known_persisted_status():
    target=replace(TARGET,goal_status='Active')
    snapshot={'task':{'type':'idle'},'goal':None,'goal_available':True,'goal_current':False}
    updated=delivery_status.with_snapshot(target,snapshot)
    assert updated.goal_status=='Active'
    assert delivery_status.status_summary(target,snapshot=snapshot).endswith('Goal status: Active')


def test_null_owner_goal_snapshot_is_unavailable_without_persisted_status():
    snapshot={'task':{'type':'idle'},'goal':None,'goal_available':True,'goal_current':False}
    target=delivery_status.with_snapshot(TARGET,snapshot)
    assert target.goal_status=='Unavailable'
    assert 'Goal status: Unavailable' in delivery_status.status_summary(TARGET,snapshot=snapshot)


def test_unloaded_complete_chat_is_loaded_then_skipped_without_consuming_allowance(monkeypatch):
    calls=install(monkeypatch,[state('notLoaded',None,False),state('idle','complete')])
    result=delivery.send_signals([TARGET],'Continue')[0]
    assert result.skipped and result.success
    assert [name for name,_ in calls]==['status','load','status']
    assert UsageLedger().usage(TARGET.key,'prompt').used==0
    details='\n'.join(row['detail'] for row in ActivityLog().read())
    assert 'Message/task status: Not loaded' in details
    assert 'Goal status: Complete' in details and 'skip automatic message' in details


def test_unloaded_idle_chat_is_loaded_and_checked_before_send(monkeypatch):
    calls=install(monkeypatch,[state('notLoaded',None,False),state()])
    result=delivery.send_signals([TARGET],'Continue')[0]
    assert result.success and not result.skipped
    assert [name for name,_ in calls]==['status','load','status','send']
    assert UsageLedger().usage(TARGET.key,'prompt').used==1
    assert any('Goal status: No goal' in row['detail'] and 'send the message' in row['detail'] for row in ActivityLog().read())


@pytest.mark.parametrize('frame',[state(None),state('notLoaded'),state('idle',None,False),RuntimeError('snapshot unavailable')])
def test_missing_or_unloaded_state_never_falls_back_to_send(monkeypatch,frame):
    calls=install(monkeypatch,[frame])
    result=delivery.send_signals([TARGET],'Continue')[0]
    assert not result.success and not any(name in ('send','steer') for name,_ in calls)
    assert any(name=='load' for name,_ in calls)
    assert 'no signal sent' in result.detail
    assert UsageLedger().usage(TARGET.key,'prompt').used==0


@pytest.mark.parametrize('goal',['complete','blocked','budgetLimited','paused'])
def test_protected_goal_skips_automatic_message(monkeypatch,goal):
    calls=install(monkeypatch,[state('idle',goal)])
    result=delivery.send_signals([TARGET],'Continue')[0]
    assert result.skipped and not any(name=='send' for name,_ in calls)


def test_running_task_is_not_restarted_automatically(monkeypatch):
    calls=install(monkeypatch,[state('active','active')])
    result=delivery.send_signals([TARGET],'Continue')[0]
    assert result.skipped and not any(name in ('send','steer') for name,_ in calls)


def test_manual_message_can_steer_but_still_requires_verified_state(monkeypatch):
    calls=install(monkeypatch,[state('active','active')])
    result=delivery.send_signals([TARGET],'Explicit message',manual=True)[0]
    assert result.success and calls[-1][0]=='steer'
    assert any(row['source']=='manual' and 'Message/task status: Running' in row['detail'] for row in ActivityLog().read())


def test_loading_failure_is_logged_and_does_not_send(monkeypatch):
    calls=install(monkeypatch,[state('notLoaded')],error=RuntimeError('writer still owned elsewhere'))
    result=delivery.send_signals([TARGET],'Continue')[0]
    assert not result.success and 'writer still owned elsewhere' in result.detail
    assert not any(name=='send' for name,_ in calls)


def test_goal_and_message_both_respect_completion_discovered_after_loading(monkeypatch):
    from recharge_ai_task import goal_control
    calls=install(monkeypatch,[state('notLoaded',None,False),state('idle','complete')])
    class Goals:
        def __init__(self,*args):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def get(self,identity):return {'threadId':identity,'status':'usageLimited'}
        def resume(self,*args,**kwargs):pytest.fail('Resumed completed goal')
    monkeypatch.setattr(goal_control,'NativeGoals',Goals)
    target=replace(TARGET,send_goal=True)
    result=delivery.send_signals([target],'Continue')[0]
    assert result.skipped and result.success
    assert not any(name in ('send','steer') for name,_ in calls)
    assert UsageLedger().usage(target.key,'goal').used==0
    assert UsageLedger().usage(target.key,'prompt').used==0
    assert any('Goal status: Complete' in e['detail'] and 'skip Goal' in e['detail'] for e in ActivityLog().read())


def test_goal_finishing_during_activation_does_not_receive_automatic_message(monkeypatch):
    from recharge_ai_task import goal_control
    calls=install(monkeypatch,[state('idle','usageLimited'),state('idle','complete')])
    class Goals:
        def __init__(self,*args):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def get(self,identity):return {'threadId':identity,'status':'usageLimited'}
        def resume(self,identity,expected,*,activate,**kwargs):activate();return True
    monkeypatch.setattr(goal_control,'NativeGoals',Goals)
    # The fake desktop models native Goal acceptance followed by completion.
    with delivery._desktop_connection(TARGET) as desktop:
        desktop.resume_goal=lambda target,expected: None
    target=replace(TARGET,send_goal=True)
    result=delivery.send_signals([target],'Continue')[0]
    assert result.success and not any(name in ('send','steer') for name,_ in calls)
    assert result.completed_actions==('goal',)
    assert UsageLedger().usage(target.key,'prompt').used==0


def test_completed_work_finishes_pending_startup_without_recreating(tmp_path,monkeypatch):
    from recharge_ai_task import queued_chats,new_chat
    queued=queued_chats.queue_chat(new_chat.NewChatRequest('codex',str(tmp_path),'Initial text',profile=str(tmp_path))).target
    queued_chats._update(queued.key,phase='created',actual=TARGET)
    monkeypatch.setattr(delivery,'send_signals',lambda targets,*a,**kw:[delivery.DeliveryResult(targets[0],True,'Completed',skipped=True,terminal_state='complete')])
    result=queued_chats.execute(queued,'Default')
    assert result.skipped and queued_chats.snapshot(queued.key)['phase']=='started'
    assert not queued_chats.needs_start(queued)


def test_status_summary_and_append_status_formatting():
    codex_target=replace(TARGET,task_status='Running',goal_status='Usage limited')
    assert delivery_status.status_summary(codex_target)=='Message status: Turn in progress (Running); Goal status: Stopped by quota'
    agy_target=Target('session','agy-1','Agy Chat',provider='antigravity',task_status='Idle',goal_status='No goal')
    assert delivery_status.append_status('Antigravity accepted the message',agy_target)==(
        'Antigravity accepted the message [Message status: No active turn (Idle); Goal status: No goal]'
    )
    existing='Message/task status: Idle (idle); Goal status: Complete (complete). Decision: skip'
    assert delivery_status.append_status(existing,codex_target)==existing
    already=delivery_status.append_status('Skipped',agy_target)
    assert delivery_status.append_status(already,agy_target)==already


def test_activity_log_records_verified_statuses_when_sending_and_skipping(monkeypatch):
    # Initial target starts with stale Unavailable statuses; live verification discovers Idle + No goal.
    stale=replace(TARGET,task_status='Not loaded',goal_status='Unavailable')
    install(monkeypatch,[state('idle',None)])
    result=delivery.send_signals([stale],'Continue')[0]
    assert result.success and not result.skipped
    rows=ActivityLog().read()
    prompt_row=next(r for r in rows if r['action']=='prompt' and r['status']=='accepted')
    signal_row=next(r for r in rows if r['action']=='signals' and r['status']=='verified')
    for row in (prompt_row,signal_row):
        assert 'Message status: No active turn (Idle)' in row['detail']
        assert 'Goal status: No goal' in row['detail']


def test_activity_log_records_statuses_for_non_codex_session_and_skipped_targets(monkeypatch):
    agy_target=Target('session','agy-1','Agy Chat',provider='antigravity',cwd='/tmp',
                      send_prompt=True,send_goal=False,task_status='Idle',goal_status='No goal')
    from recharge_ai_task import session_delivery
    monkeypatch.setattr(session_delivery,'continue_session',lambda target,text:'Antigravity accepted the message in saved chat agy-1')
    sent=delivery.send_signals([agy_target],'Continue',manual=True)[0]
    assert sent.success and not sent.skipped
    rows=ActivityLog().read()
    for action,status in (('prompt','accepted'),('signals','verified')):
        row=next(r for r in rows if r['action']==action and r['status']==status)
        assert 'Message status: No active turn (Idle)' in row['detail']
        assert 'Goal status: No goal' in row['detail']

    # Skip due to empty prompt or limit reached still logs Message status and Goal status.
    no_actions=replace(agy_target,id='agy-2',send_prompt=False,send_goal=False,task_status='Saved',goal_status='No goal')
    skipped=delivery.send_signals([no_actions],'Continue')[0]
    assert skipped.skipped
    skip_row=ActivityLog().read()[-1]
    assert skip_row['action']=='signals' and skip_row['status']=='skipped'
    assert 'Message status: Saved session (Saved)' in skip_row['detail']
    assert 'Goal status: No goal' in skip_row['detail']

    # Skip due to running live task logs the verified live statuses on both prompt and signals rows.
    install(monkeypatch,[state('active','active')])
    running_skip=delivery.send_signals([replace(TARGET,task_status='Idle',goal_status='Unavailable')],'Continue')[0]
    assert running_skip.skipped
    recent=ActivityLog().read()[-2:]
    for row in recent:
        assert row['status']=='skipped'
        assert 'Message status: Turn in progress (Running)' in row['detail']
        assert 'Goal status: Active' in row['detail']


def test_activity_log_records_verified_statuses_on_send_failure_and_uncertain(monkeypatch):
    from recharge_ai_task.codex_ipc import DeliveryUncertain
    calls=install(monkeypatch,[state('idle','error')])
    with delivery._desktop_connection(TARGET) as desktop:
        desktop.send=lambda *a:(_ for _ in ()).throw(DeliveryUncertain('Timed out waiting for acknowledgement'))
    result=delivery.send_signals([replace(TARGET,task_status='Not loaded',goal_status='Unavailable')],'Continue')[0]
    assert not result.success and result.uncertain
    rows=ActivityLog().read()[-2:]
    for row in rows:
        assert row['status']=='uncertain'
        assert 'Message status: No active turn (Idle)' in row['detail']
        assert 'Goal status: Error' in row['detail']

    # Crashed worker recovery in watch_state also records Message status and Goal status.
    from recharge_ai_task import watch_state
    import json
    watch_state.from_dict({'in_flight':[json.dumps(['codex','thread','/profile','chosen']),'Chat','proj']})
    recovered=ActivityLog().read()[-1]
    assert recovered['status']=='uncertain'
    assert 'Message status:' in recovered['detail'] and 'Goal status:' in recovered['detail']


def test_watch_log_includes_message_and_goal_statuses_when_not_sending(monkeypatch):
    import threading
    from recharge_ai_task import antigravity, session_catalog, watch
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.quota import Quota, RateWindow
    target=Target('session','s-1','Saved Chat',provider='antigravity',instance='/other-profile',
                  send_prompt=True,send_goal=False,task_status='Idle',goal_status='No goal')
    cfg=AppConfig(provider='antigravity',desktop_targets=[target.to_dict()],recipient_keys=[target.key],
                  continue_prompt='Continue',grace_seconds=0,poll_seconds=1)
    cfg.save()
    lines=[]
    stop=threading.Event()
    def record_status(text):
        lines.append(text)
        if 'Saved Chat' in text:
            stop.set()
    monkeypatch.setattr(watch,'_log_status',record_status)
    monkeypatch.setattr(antigravity,'fetch_antigravity_quota',lambda binary=None: Quota(
        'antigravity',RateWindow(20,300,9999999999),None,False,
    ))
    monkeypatch.setattr(session_catalog,'quota_profile_matches',lambda t: False)
    monkeypatch.setattr(session_catalog,'validate_session',lambda t: t)
    state=watch.WatchState(pending=True,wake_at=0)
    watch.run_desktop_watch(watch.WatchConfig(
        provider='antigravity',desktop_targets=(target,),continue_prompt='Continue',
        grace_seconds=0,poll_seconds=1,state=state,
        settings_provider=AppConfig.load,
    ),stop)
    assert any('Saved Chat' in line and 'Message status: No active turn (Idle); Goal status: No goal' in line for line in lines)
    last_row=ActivityLog().read()[-1]
    assert last_row['status']=='failed'
    assert 'Message status: No active turn (Idle); Goal status: No goal' in last_row['detail']
