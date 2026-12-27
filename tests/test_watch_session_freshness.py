"""Watch gates use current session status without changing saved delivery policy."""
from dataclasses import replace

import pytest

from recharge_ai_task import antigravity, claude, muse, session_catalog, watch
from recharge_ai_task.quota import Quota, RateWindow
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target


@pytest.mark.parametrize('provider,module,fetch_name', [
    ('antigravity', antigravity, 'fetch_antigravity_quota'),
    ('claude', claude, 'fetch_claude_quota'),
    ('muse', muse, 'fetch_muse_quota'),
])
@pytest.mark.parametrize('fresh_status,should_send', [('Idle', True), ('Running', False), ('Waiting for approval', False), ('Unavailable', False), ('Unknown', False)])
def test_watcher_session_gate_uses_fresh_status_and_preserves_policy(monkeypatch, provider, module, fetch_name, fresh_status, should_send):
    target = Target('session', 'chosen', 'Chat', instance='/profile', provider=provider,
                    endpoint='/profile/session', cwd='/project', task_status='Running',
                    send_prompt=True, send_goal=False, custom_prompt='Selected', prompt_limit=3)
    fresh = replace(target, task_status=fresh_status, custom_prompt=None, prompt_limit=None)
    monkeypatch.setattr(session_catalog, 'validate_session', lambda value: fresh)
    monkeypatch.setattr(session_catalog, 'quota_profile_matches', lambda *args, **kwargs: True)
    monkeypatch.setattr(module, fetch_name, lambda *args: Quota('fixture', RateWindow(0, 300, 100), None, False))
    sent = []
    def send(items, text, **kwargs):
        sent.append(items[0])
        return [DeliveryResult(items[0], True, 'accepted')]
    monkeypatch.setattr(watch, 'send_signals', send)
    now = [100.0]
    monkeypatch.setattr(watch.time, 'time', lambda: now[0])
    class Stop:
        def __init__(self): self.waits = 0
        def is_set(self): return self.waits >= 1
        def wait(self, seconds): self.waits += 1; now[0] += seconds
    state = watch.WatchState(startup_checked=True, pending=True, seen_resets={(300, 100)})
    config = watch.WatchConfig(provider=provider, desktop_targets=(target,), state=state, poll_seconds=60)
    assert watch.run_desktop_watch(config, Stop()) == 0
    assert bool(sent) is should_send
    if sent:
        assert sent[0].task_status == 'Idle'
        assert sent[0].custom_prompt == 'Selected' and sent[0].prompt_limit == 3
        assert sent[0].identity == target.identity


def test_watcher_session_gate_withholds_unreadable_identity(monkeypatch):
    from recharge_ai_task.activity import ActivityLog
    target = Target('session', 'chosen', 'Chat', instance='/profile', provider='antigravity',
                    endpoint='/profile/session', cwd='/project', task_status='Idle', send_prompt=True)
    monkeypatch.setattr(session_catalog, 'validate_session', lambda _: (_ for _ in ()).throw(ValueError('identity changed')))
    monkeypatch.setattr(session_catalog, 'quota_profile_matches', lambda *args, **kwargs: True)
    monkeypatch.setattr(antigravity, 'fetch_antigravity_quota', lambda *args: Quota('fixture', RateWindow(0, 300, 100), None, False))
    sent = []
    lines = []
    monkeypatch.setattr(watch, '_log_status', lines.append)
    monkeypatch.setattr(watch, 'send_signals', lambda *args, **kwargs: sent.append(args))
    class Stop:
        def __init__(self): self.done = False
        def is_set(self): return self.done
        def wait(self, seconds): self.done = True
    state = watch.WatchState(startup_checked=True, pending=True, seen_resets={(300, 100)})
    watch.run_desktop_watch(watch.WatchConfig(provider='antigravity', desktop_targets=(target,), state=state), Stop())
    assert not sent and target.key not in state.delivered
    assert any('Session could not be validated' in line and 'Message status: Status unavailable (Unavailable)' in line
               and 'Goal status: Unavailable' in line for line in lines)
    row = ActivityLog().read()[-1]
    assert row['status'] == 'skipped' and 'Goal status: Unavailable' in row['detail']


def test_watcher_session_gate_rejects_replaced_identity(monkeypatch):
    target = Target('session', 'chosen', 'Chat', instance='/profile', provider='antigravity',
                    endpoint='/profile/session', cwd='/project', task_status='Idle', send_prompt=True)
    monkeypatch.setattr(session_catalog, 'validate_session', lambda _: replace(target, id='replacement'))
    monkeypatch.setattr(session_catalog, 'quota_profile_matches', lambda *args, **kwargs: True)
    monkeypatch.setattr(antigravity, 'fetch_antigravity_quota', lambda *args: Quota('fixture', RateWindow(0, 300, 100), None, False))
    sent = []
    monkeypatch.setattr(watch, 'send_signals', lambda *args, **kwargs: sent.append(args))
    class Stop:
        def __init__(self): self.done = False
        def is_set(self): return self.done
        def wait(self, seconds): self.done = True
    state = watch.WatchState(startup_checked=True, pending=True, seen_resets={(300, 100)})
    watch.run_desktop_watch(watch.WatchConfig(provider='antigravity', desktop_targets=(target,), state=state), Stop())
    assert not sent and target.key not in state.delivered
