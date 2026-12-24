"""No-quota monitors retain policies and fail closed across settings and restarts."""
from dataclasses import replace
import json

import pytest

from recharge_ai_task import followup_queue, google_ai, opencode, session_catalog, session_delivery
from recharge_ai_task import target_delivery, watch, watch_state
from recharge_ai_task.config import AppConfig
from recharge_ai_task.targets import Target


@pytest.fixture(params=['opencode', 'gemini'])
def monitored(request, monkeypatch, tmp_path):
    target = Target('session', 'quota-chat', 'Quota chat', provider=request.param,
                    instance=str(tmp_path), cwd=str(tmp_path), task_status='Error',
                    last_active_at=100, send_prompt=True, send_goal=False,
                    custom_prompt='Custom recovery', prompt_limit=3)
    fresh = replace(target, send_prompt=None, send_goal=None, custom_prompt=None, prompt_limit=None)
    monkeypatch.setattr(session_catalog, 'validate_session', lambda *_: fresh)
    monkeypatch.setattr(session_catalog, 'quota_profile_matches', lambda *_: True)
    monkeypatch.setattr(opencode, 'session_limit_state', lambda *_: 'quota')
    monkeypatch.setattr(google_ai, 'gemini_session_limit_state', lambda *_: 'quota')
    monkeypatch.setattr(followup_queue, 'process_followups', lambda *_, **__: [])
    monkeypatch.setattr(watch.time, 'time', lambda: 200)
    return target


def run_once(target, *, state=None, settings_provider=None, checkpoint=None):
    class Stop:
        stopped = False
        def is_set(self): return self.stopped
        def wait(self, _): self.stopped = True
    config = watch.WatchConfig(provider=target.provider, desktop_targets=(target,),
                               grace_seconds=0, state=state, settings_provider=settings_provider,
                               checkpoint=checkpoint)
    assert watch.run_desktop_watch(config, Stop()) == 0


def test_monitor_preserves_target_actions_message_and_limits(monitored, monkeypatch):
    captured = []
    def send(targets, message, **kwargs):
        captured.append(targets[0])
        return [target_delivery.DeliveryResult(targets[0], True, 'accepted')]
    monkeypatch.setattr(watch, 'send_signals', send)
    run_once(monitored)
    assert len(captured) == 1
    assert captured[0].custom_prompt == monitored.custom_prompt
    assert captured[0].prompt_limit == 3
    assert captured[0].send_prompt is True and captured[0].send_goal is False


def test_zero_target_limit_never_contacts_provider(monitored, monkeypatch):
    monkeypatch.setattr(target_delivery, 'deliver_targets', lambda *_, **__: pytest.fail('Zero limit bypassed'))
    run_once(replace(monitored, prompt_limit=0))


@pytest.mark.parametrize('uncertain', [False, True])
def test_checkpoint_prevents_replaying_same_turn_after_restart(monitored, monkeypatch, uncertain):
    captured = []
    checkpoints = []
    def send(targets, message, **kwargs):
        captured.append(targets[0])
        assert checkpoints[-1]['noquota_attempts'][monitored.key] == 100
        return [target_delivery.DeliveryResult(targets[0], not uncertain, 'result',
                                                retryable=False, uncertain=uncertain)]
    monkeypatch.setattr(watch, 'send_signals', send)
    state = watch.WatchState()
    run_once(monitored, state=state, checkpoint=lambda value: checkpoints.append(watch_state.to_dict(value)))
    restored = watch_state.from_dict(json.loads(json.dumps(watch_state.to_dict(state))))
    run_once(monitored, state=restored)
    assert len(captured) == 1


def test_retryable_failure_can_retry(monitored, monkeypatch):
    clock = [200.0]
    monkeypatch.setattr(watch.time, 'time', lambda: clock[0])
    captured = []
    def send(targets, message, **kwargs):
        captured.append(targets[0])
        return [target_delivery.DeliveryResult(targets[0], False, 'not sent', retryable=True)]
    monkeypatch.setattr(watch, 'send_signals', send)
    state = watch.WatchState()
    run_once(monitored, state=state)
    # Immediate retry at the same timestamp is held back by durable backoff.
    run_once(monitored, state=state)
    assert len(captured) == 1
    clock[0] += 6.0
    run_once(monitored, state=state)
    assert len(captured) == 2


@pytest.mark.parametrize('mode', ['empty', 'revoked', 'unreadable'])
def test_disabled_or_unreadable_live_settings_never_replay_initial_targets(monitored, monkeypatch, mode):
    class Settings:
        def monitored_targets(self, _): return [] if mode == 'empty' else [monitored]
        def targets(self): return []
    def settings():
        if mode == 'unreadable':
            raise OSError('Cannot read settings')
        return Settings()
    monkeypatch.setattr(watch, 'send_signals', lambda *_, **__: pytest.fail('Revoked target sent'))
    run_once(monitored, settings_provider=settings)


def test_live_settings_preserve_latest_policy(monitored, monkeypatch):
    AppConfig(desktop_targets=[replace(monitored, prompt_limit=1, custom_prompt='New text').to_dict()],
              recipient_keys=[monitored.key], continue_prompt='Latest default').save()
    captured = []
    def send(targets, message, **kwargs):
        captured.append((targets[0], message))
        return [target_delivery.DeliveryResult(targets[0], True, 'accepted')]
    monkeypatch.setattr(watch, 'send_signals', send)
    run_once(monitored, settings_provider=AppConfig.load)
    assert len(captured) == 1
    assert captured[0][0].custom_prompt == 'New text'
    assert captured[0][0].prompt_limit == 1
    assert captured[0][1] == 'Latest default'


def test_started_queued_chat_enters_normal_recovery(monitored, monkeypatch):
    from recharge_ai_task import queued_chats
    queued = replace(monitored, tracking_key='queued-tracking-key', new_chat={'provider': monitored.provider})
    monkeypatch.setattr(queued_chats, 'hydrate', lambda target: target)
    monkeypatch.setattr(queued_chats, 'needs_start', lambda _: False)
    monkeypatch.setattr(queued_chats, 'snapshot', lambda _: {'phase': 'started'})
    captured = []
    def send(targets, message, **kwargs):
        captured.append(targets[0])
        return [target_delivery.DeliveryResult(targets[0], True, 'accepted')]
    monkeypatch.setattr(watch, 'send_signals', send)
    run_once(queued)
    assert len(captured) == 1
    assert captured[0].key == queued.key and captured[0].new_chat == queued.new_chat


@pytest.mark.parametrize('status', ['Error', 'Running', 'Unavailable'])
def test_followup_waits_for_confirmed_idle_chat(monitored, monkeypatch, status):
    monkeypatch.setattr(session_catalog, 'validate_session', lambda _: replace(monitored, task_status=status))
    monkeypatch.setattr(session_delivery, 'active_session', lambda _: False)
    monkeypatch.setattr(followup_queue, '_last_dispatched_at', lambda _: None)
    monkeypatch.setattr(followup_queue, '_dispatch_session_watched', lambda *_, **__: pytest.fail('Chat not idle'))
    assert followup_queue._process_session_target(monitored, monitored, None,
        cooldown_seconds=0, settle_seconds=0, now=200, enter_presses=1, key_delay=0) == []


@pytest.mark.parametrize('provider', ['opencode', 'gemini'])
def test_noquota_queued_new_chat_respects_per_task_queued_at_after_worker_running(tmp_path, monkeypatch, provider):
    from recharge_ai_task import queued_chats
    from recharge_ai_task.new_chat import NewChatRequest

    clock = [1000.0]
    monkeypatch.setattr(watch.time, 'time', lambda: clock[0])
    monkeypatch.setattr(followup_queue, 'process_followups', lambda *_, **__: [])
    executed = []

    def fake_execute(target, _msg, **_kw):
        executed.append((target.key, clock[0]))
        return target_delivery.DeliveryResult(target, True, 'started')

    monkeypatch.setattr(queued_chats, 'execute', fake_execute)

    # Worker starts at t=1000, task is queued later at t=1200 with grace=60s.
    target = queued_chats.queue_chat(NewChatRequest(provider, str(tmp_path), 'Start later')).target
    with queued_chats._db() as db:
        db.execute("UPDATE tasks SET queued_at=? WHERE key=?", (1200.0, target.key))

    class RunningWorkerStop:
        polls = 0

        def is_set(self):
            return self.polls >= 3

        def wait(self, _seconds):
            self.polls += 1
            if self.polls == 1:
                clock[0] = 1230.0  # worker running 230s >= 60s, task age 30s < 60s
            elif self.polls == 2:
                clock[0] = 1260.0  # task age 60s >= 60s

    cfg = watch.WatchConfig(provider=provider, desktop_targets=(target,), grace_seconds=60, poll_seconds=1)
    assert watch.run_desktop_watch(cfg, RunningWorkerStop()) == 0
    assert executed == [(target.key, 1260.0)]


@pytest.mark.parametrize('provider', ['opencode', 'gemini'])
def test_noquota_queued_new_chat_survives_worker_restart_without_resetting_grace(tmp_path, monkeypatch, provider):
    from recharge_ai_task import queued_chats
    from recharge_ai_task.new_chat import NewChatRequest

    clock = [2000.0]
    monkeypatch.setattr(watch.time, 'time', lambda: clock[0])
    monkeypatch.setattr(followup_queue, 'process_followups', lambda *_, **__: [])
    executed = []

    def fake_execute(target, _msg, **_kw):
        executed.append((target.key, clock[0]))
        return target_delivery.DeliveryResult(target, True, 'started')

    monkeypatch.setattr(queued_chats, 'execute', fake_execute)

    target = queued_chats.queue_chat(NewChatRequest(provider, str(tmp_path), 'Restarted')).target
    with queued_chats._db() as db:
        db.execute("UPDATE tasks SET queued_at=? WHERE key=?", (1940.0, target.key))  # queued 60s ago

    class OneTickStop:
        done = False

        def is_set(self):
            return self.done

        def wait(self, _seconds):
            self.done = True

    cfg = watch.WatchConfig(provider=provider, desktop_targets=(target,), grace_seconds=60, poll_seconds=1)
    assert watch.run_desktop_watch(cfg, OneTickStop()) == 0
    assert executed == [(target.key, 2000.0)]
