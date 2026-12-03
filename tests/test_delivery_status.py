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
