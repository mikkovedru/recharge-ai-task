"""Missing routers may launch before a send; accepted input is never replayed."""
from dataclasses import replace

import pytest

from recharge_ai_task import target_delivery as delivery, desktop_router
from recharge_ai_task.codex_ipc import DeliveryUncertain
from recharge_ai_task.targets import Target


def test_refused_router_launches_before_exact_owner_message(monkeypatch, tmp_path):
    monkeypatch.setattr(delivery.sys, 'platform', 'linux')
    endpoint = str(tmp_path / 'ipc/ipc.sock')
    target = Target('thread', 'chosen', 'Chosen', instance=str(tmp_path), endpoint=endpoint)
    entered, opened, sent = [], [], []
    class Desktop:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self):
            entered.append(True)
            if len(entered) == 1:
                raise RuntimeError('missing router') from ConnectionRefusedError()
            return self
        def __exit__(self, *args): pass
        def owner(self, thread):
            assert thread == 'chosen'
            return 'exact-owner'
        def status_snapshot(self, thread, owner): return {'task': {'type': 'idle'}, 'goal': None, 'goal_available': True}
        def send(self, thread, message, owner): sent.append((thread, message, owner))
    monkeypatch.setattr(delivery, 'DesktopIPC', Desktop)
    monkeypatch.setattr(desktop_router, 'ensure_router', lambda t: opened.append(t.key) or endpoint)
    result, = delivery.deliver_targets([target], 'Continue')
    assert result.success
    assert opened == [target.key] and len(entered) == 2
    assert sent == [('chosen', 'Continue', 'exact-owner')]


def test_missing_saved_endpoint_can_use_verified_profile_router(monkeypatch, tmp_path):
    monkeypatch.setattr(delivery.sys, 'platform', 'linux')
    target = Target('thread', 'chosen', 'Chosen', instance=str(tmp_path))
    endpoint = str(tmp_path / 'ipc/ipc.sock')
    opened = []
    monkeypatch.setattr(desktop_router, 'ensure_router', lambda t: opened.append(t) or endpoint)
    class Desktop:
        def __init__(self, address, **kwargs): assert address == endpoint
        def __enter__(self): return 'verified connection'
        def __exit__(self, *args): pass
    monkeypatch.setattr(delivery, 'DesktopIPC', Desktop)
    with delivery._desktop_connection(target) as connection:
        assert connection == 'verified connection'
    assert opened == [target]


def test_uncertain_message_never_launches_or_replays(monkeypatch, tmp_path):
    target = Target('thread', 'chosen', 'Chosen', instance=str(tmp_path), endpoint=str(tmp_path/'ipc/ipc.sock'))
    sent = []
    class Desktop:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def owner(self, thread): return 'owner'
        def status_snapshot(self, *args): return {'task': {'type': 'idle'}, 'goal': None, 'goal_available': True}
        def send(self, *args):
            sent.append(True)
            raise DeliveryUncertain('acknowledgement lost')
    monkeypatch.setattr(delivery, 'DesktopIPC', Desktop)
    monkeypatch.setattr(desktop_router, 'ensure_router', lambda t: pytest.fail('Launched after an unconfirmed send'))
    result, = delivery.deliver_targets([target], 'Continue')
    assert not result.success and result.uncertain and not result.retryable
    assert sent == [True]


@pytest.mark.parametrize('saved', [None, True, False])
def test_automatic_router_launch_defaults_on_and_preserves_explicit_choice(saved):
    import json
    from recharge_ai_task.config import AppConfig, config_path
    data = {} if saved is None else {'launch_codex_desktop': saved}
    config_path().write_text(json.dumps(data))
    config = AppConfig.load()
    assert config.launch_codex_desktop is (True if saved is None else saved)
    config.save()
    assert AppConfig.load().launch_codex_desktop is config.launch_codex_desktop
