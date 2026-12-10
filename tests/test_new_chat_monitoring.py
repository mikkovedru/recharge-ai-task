"""Pending chats use the monitor's verified quota and grace, not the composer."""
from dataclasses import replace

from recharge_ai_task import queued_chats, watch
from recharge_ai_task.new_chat import NewChatRequest
from recharge_ai_task.targets import Target
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.config import AppConfig
from test_watch import run_snapshots, AVAILABLE, BLOCKED


def pending(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    return queued_chats.queue_chat(NewChatRequest('codex', str(tmp_path), 'First message', profile=str(tmp_path))).target


def capture(monkeypatch):
    calls=[]
    def execute(target, message, **kwargs):
        assert kwargs['still_enabled']() and kwargs['startup_only']
        calls.append((target.key, watch.time.time()))
        queued_chats._update(target.key, phase='started', actual=Target('thread','native','New',instance=target.instance))
        return DeliveryResult(target, True, 'Started', completed_actions=('prompt',))
    monkeypatch.setattr(queued_chats, 'execute', execute)
    return calls


def test_queued_chat_waits_for_exhausted_quota_to_recover_and_grace(tmp_path, monkeypatch):
    target=pending(tmp_path, monkeypatch)
    calls=capture(monkeypatch)
    run_snapshots(monkeypatch, [BLOCKED,BLOCKED,AVAILABLE,AVAILABLE], selected=(target,), grace=30)
    assert calls==[(target.key,190)]


def test_available_quota_starts_only_new_task_after_grace(tmp_path, monkeypatch):
    target=pending(tmp_path, monkeypatch)
    existing=Target('thread','existing','Existing',send_prompt=True,send_goal=False)
    calls=capture(monkeypatch)
    sent,_=run_snapshots(monkeypatch, [AVAILABLE,AVAILABLE,AVAILABLE], selected=(existing,target), grace=30)
    assert calls==[(target.key,130)]
    assert sent==[]  # Adding a new task never sends to unrelated existing targets.


def test_failed_quota_checks_never_start_pending_chat(tmp_path, monkeypatch):
    target=pending(tmp_path, monkeypatch)
    calls=capture(monkeypatch)
    run_snapshots(monkeypatch, [RuntimeError('offline'), RuntimeError('offline')], selected=(target,))
    assert calls==[]


def test_unchecked_profile_cannot_start_pending_chat(tmp_path, monkeypatch):
    target=pending(tmp_path, monkeypatch)
    other=tmp_path/'other';other.mkdir()
    target=replace(target, instance=str(other))
    calls=capture(monkeypatch)
    run_snapshots(monkeypatch, [AVAILABLE,AVAILABLE], selected=(target,))
    assert calls==[]


def test_stop_requested_before_worker_poll_never_starts(tmp_path, monkeypatch):
    target=pending(tmp_path, monkeypatch)
    monkeypatch.setattr(queued_chats,'execute',lambda *a,**kw: (_ for _ in ()).throw(AssertionError('Created after stop')))
    class Stop:
        def is_set(self): return True
    assert watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(target,)),Stop())==0


def test_gemini_queued_chat_starts_under_monitoring_after_grace(tmp_path, monkeypatch):
    from recharge_ai_task.pty_backend import StopEvent
    from recharge_ai_task.targets import Target as _T
    target=queued_chats.queue_chat(NewChatRequest('gemini',str(tmp_path),'First message')).target
    stop=StopEvent()
    calls=[]
    def execute(t, message, **kwargs):
        assert kwargs['still_enabled']() and kwargs['startup_only']
        calls.append(t.key)
        queued_chats._update(t.key, phase='started', actual=_T('session','11111111-2222-3333-4444-555555555555','New',provider='gemini'))
        stop.set()
        return DeliveryResult(t, True, 'Started', completed_actions=('prompt',))
    monkeypatch.setattr(queued_chats,'execute',execute)
    config=watch.WatchConfig(provider='gemini',desktop_targets=(target,),grace_seconds=0,poll_seconds=1)
    assert watch.run_desktop_watch(config,stop)==0
    assert calls==[target.key]
    assert queued_chats.snapshot(target.key)['phase']=='started'


def test_opencode_queued_chat_starts_under_monitoring_after_grace(tmp_path, monkeypatch):
    from recharge_ai_task.pty_backend import StopEvent
    from recharge_ai_task.targets import Target as _T
    target=queued_chats.queue_chat(NewChatRequest('opencode',str(tmp_path),'First message')).target
    stop=StopEvent()
    calls=[]
    def execute(t, message, **kwargs):
        assert kwargs['still_enabled']() and kwargs['startup_only']
        calls.append(t.key)
        queued_chats._update(t.key, phase='started', actual=_T('session','ses_new','New',provider='opencode'))
        stop.set()
        return DeliveryResult(t, True, 'Started', completed_actions=('prompt',))
    monkeypatch.setattr(queued_chats,'execute',execute)
    config=watch.WatchConfig(provider='opencode',desktop_targets=(target,),grace_seconds=0,poll_seconds=1)
    assert watch.run_desktop_watch(config,stop)==0
    assert calls==[target.key]
    assert queued_chats.snapshot(target.key)['phase']=='started'
