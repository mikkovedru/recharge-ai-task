"""Queued chat lifecycle tests; no external provider is contacted."""
from dataclasses import replace

import pytest

from recharge_ai_task import new_chat, queued_chats, target_delivery
from recharge_ai_task.config import AppConfig
from recharge_ai_task.new_chat import NewChatRequest, NewChatResult
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target


@pytest.fixture
def queued(tmp_path, monkeypatch):
    monkeypatch.setenv('RECHARGE_AI_TASK_CONFIG_DIR', str(tmp_path / 'settings'))
    profile = tmp_path / 'codex'
    profile.mkdir()
    work = tmp_path / 'project'
    work.mkdir()
    def no_provider(*args, **kwargs):
        pytest.fail('A queued chat must not contact a provider before execution')
    monkeypatch.setattr(new_chat, 'start_chat', no_provider)
    request = NewChatRequest('codex', str(work), 'Initial instructions', 'Finish the work', str(profile),
                             project_name='Project')
    return queued_chats.queue_chat(request).target


def test_queuing_persists_selected_task_while_monitoring_is_off(queued):
    config = AppConfig.load()
    assert not config.monitoring_enabled
    assert queued.kind == 'new_chat'
    assert queued.key in config.recipient_keys
    assert queued.key in {target.key for target in config.chosen_targets()}
    restored = next(target for target in config.all_targets() if target.key == queued.key)
    assert restored.new_chat == queued.new_chat
    assert restored.custom_prompt == 'Initial instructions'
    assert restored.signal_actions() == (True, True)
    assert queued_chats.snapshot(queued.key)['phase'] == 'queued'


def _stub_creation(monkeypatch, queued):
    calls = []
    actual = Target('thread', 'native-id', 'Created', instance=queued.instance, cwd=queued.cwd,
                    provider='codex', project_name='Project')
    def create(request, *, send_initial, allocated):
        assert not send_initial
        calls.append(request)
        allocated(actual)
        return NewChatResult('Created', actual)
    monkeypatch.setattr(new_chat, 'start_chat', create)
    return actual, calls


def test_quota_checked_execution_creates_once_and_preserves_tracking_key(queued, monkeypatch):
    actual, calls = _stub_creation(monkeypatch, queued)
    deliveries = []
    def send(targets, message, **kwargs):
        routed = targets[0]
        deliveries.append((routed, message, kwargs))
        return [DeliveryResult(routed, True, 'accepted', completed_actions=('prompt', 'goal'))]
    monkeypatch.setattr(target_delivery, 'send_signals', send)
    result = queued_chats.execute(queued, 'fallback', still_enabled=lambda: True)
    assert result.success and len(calls) == 1 and len(deliveries) == 1
    assert deliveries[0][0].id == actual.id
    assert deliveries[0][0].key == queued.key
    assert deliveries[0][0].new_chat is None
    assert deliveries[0][2]['initial_goal'] is True
    state = queued_chats.snapshot(queued.key)
    assert state['phase'] == 'started'
    assert set(state['completed']) == {'prompt', 'goal'}
    restored = queued_chats.hydrate(queued)
    assert restored.id == actual.id and restored.key == queued.key
    assert restored.new_chat == queued.new_chat
    assert not queued_chats.needs_start(restored)
    queued_chats.execute(restored, 'next message')
    assert len(calls) == 1  # Existing chat is reused, not created again.


def test_manual_send_does_not_create_queued_chat(queued, monkeypatch):
    monkeypatch.setattr(target_delivery, 'deliver_targets', lambda *args, **kwargs: pytest.fail('Delivered an uncreated chat'))
    result = target_delivery.send_signals([queued], 'fallback', manual=True)[0]
    assert result.skipped
    assert queued_chats.snapshot(queued.key)['phase'] == 'queued'


@pytest.mark.parametrize('limited_action', ['prompt', 'goal'])
def test_zero_allowance_does_not_create_chat(queued, limited_action):
    target = replace(queued, **{limited_action + '_limit': 0})
    result = queued_chats.execute(target, 'fallback')
    assert result.skipped
    assert queued_chats.snapshot(target.key)['phase'] == 'queued'


def test_stopped_before_creation_does_not_create(queued):
    result = queued_chats.execute(queued, 'fallback', still_enabled=lambda: False)
    assert not result.success and result.retryable
    row = queued_chats.snapshot(queued.key)
    assert row['phase'] == 'queued' and row['actual'] is None and row['owner'] is None


def test_stop_after_creation_retains_chat_without_sending(queued, monkeypatch):
    actual, calls = _stub_creation(monkeypatch, queued)
    monkeypatch.setattr(target_delivery, 'send_signals', lambda *args, **kwargs: pytest.fail('Sent after monitoring stopped'))
    states = iter([True, True, False])
    result = queued_chats.execute(queued, 'fallback', still_enabled=lambda: next(states))
    assert not result.success and result.retryable and len(calls) == 1
    row = queued_chats.snapshot(queued.key)
    assert row['phase'] == 'created' and row['actual']['id'] == actual.id and row['owner'] is None
    assert queued_chats.hydrate(queued).key == queued.key


def test_interrupted_creation_is_blocked_without_retry(queued, monkeypatch):
    queued_chats._update(queued.key, phase='creating', owner=99999999)
    monkeypatch.setattr('recharge_ai_task.delivery_policy.UsageLedger._owner_alive', lambda owner, created_at=None: False)
    result = queued_chats.execute(queued, 'fallback')
    assert not result.success and result.uncertain and not result.retryable
    assert queued_chats.snapshot(queued.key)['phase'] == 'uncertain'
    again = queued_chats.execute(queued, 'fallback')
    assert again.uncertain and not again.retryable


def test_uncertain_delivery_blocks_duplicate_creation_or_send(queued, monkeypatch):
    _, calls = _stub_creation(monkeypatch, queued)
    deliveries = []
    def uncertain(targets, *args, **kwargs):
        deliveries.append(targets[0])
        return [DeliveryResult(targets[0], False, 'Unknown result', retryable=False, uncertain=True)]
    monkeypatch.setattr(target_delivery, 'send_signals', uncertain)
    first = queued_chats.execute(queued, 'fallback')
    second = queued_chats.execute(queued, 'fallback')
    assert first.uncertain and second.uncertain
    assert len(calls) == len(deliveries) == 1
    assert queued_chats.snapshot(queued.key)['phase'] == 'uncertain'


def test_restart_after_stop_sends_to_retained_chat_without_recreating(queued, monkeypatch):
    actual, calls = _stub_creation(monkeypatch, queued)
    state = iter([True, True, False])
    queued_chats.execute(queued, 'fallback', still_enabled=lambda: next(state))
    delivered = []
    def send(targets, message, **kwargs):
        delivered.append(targets[0])
        return [DeliveryResult(targets[0], True, 'accepted', completed_actions=('prompt', 'goal'))]
    monkeypatch.setattr(target_delivery, 'send_signals', send)
    result = queued_chats.execute(queued, 'fallback', still_enabled=lambda: True)
    assert result.success and len(calls) == 1 and len(delivered) == 1
    assert delivered[0].id == actual.id and delivered[0].key == queued.key


def test_confirmed_action_is_not_repeated_after_partial_delivery(queued, monkeypatch):
    _, calls = _stub_creation(monkeypatch, queued)
    delivered = []
    def send(targets, message, **kwargs):
        target = targets[0]
        delivered.append(target.signal_actions())
        if len(delivered) == 1:
            return [DeliveryResult(target, False, 'Goal verified, message rejected',
                                   completed_actions=('goal',))]
        return [DeliveryResult(target, True, 'Message accepted', completed_actions=('prompt',))]
    monkeypatch.setattr(target_delivery, 'send_signals', send)
    first = queued_chats.execute(queued, 'fallback')
    assert not first.success and queued_chats.snapshot(queued.key)['phase'] == 'created'
    second = queued_chats.execute(queued, 'fallback')
    assert second.success and queued_chats.snapshot(queued.key)['phase'] == 'started'
    assert delivered == [(True, True), (True, False)]
    assert len(calls) == 1


def test_model_and_effort_persist_across_queue_and_execute(tmp_path, monkeypatch):
    monkeypatch.setenv('RECHARGE_AI_TASK_CONFIG_DIR', str(tmp_path / 'settings'))
    profile = tmp_path / 'codex'
    profile.mkdir()
    work = tmp_path / 'project'
    work.mkdir()
    request = NewChatRequest('codex', str(work), 'Use model', str(profile), model='gpt-5.4', effort='high')
    target = queued_chats.queue_chat(request).target
    assert target.new_chat['model'] == 'gpt-5.4'
    assert target.new_chat['effort'] == 'high'

    reloaded = next(t for t in AppConfig.load().all_targets() if t.key == target.key)
    assert reloaded.new_chat['model'] == 'gpt-5.4'
    assert reloaded.new_chat['effort'] == 'high'

    actual, calls = _stub_creation(monkeypatch, reloaded)
    monkeypatch.setattr(
        target_delivery,
        'send_signals',
        lambda targets, message, **kwargs: [DeliveryResult(targets[0], True, 'accepted', completed_actions=('prompt',))],
    )
    result = queued_chats.execute(reloaded, 'fallback', still_enabled=lambda: True)
    assert result.success
    assert len(calls) == 1
    assert calls[0].model == 'gpt-5.4'
    assert calls[0].effort == 'high'
    assert queued_chats.hydrate(reloaded).id == actual.id


def test_legacy_queued_chat_without_model_or_effort_executes(queued, monkeypatch):
    legacy_payload = {k: v for k, v in queued.new_chat.items() if k not in ('model', 'effort')}
    legacy_payload['removed_key'] = 'ignore-me'
    legacy_target = replace(queued, new_chat=legacy_payload)
    _, calls = _stub_creation(monkeypatch, legacy_target)
    monkeypatch.setattr(
        target_delivery,
        'send_signals',
        lambda targets, message, **kwargs: [
            DeliveryResult(targets[0], True, 'accepted', completed_actions=('prompt', 'goal'))
        ],
    )
    result = queued_chats.execute(legacy_target, 'fallback', still_enabled=lambda: True)
    assert result.success
    assert len(calls) == 1
    assert calls[0].model == '' and calls[0].effort == ''


def test_recycled_pid_recovers_creating_task_while_matching_identity_stays_live(queued):
    import os
    from recharge_ai_task.delivery_policy import process_create_time

    actual = process_create_time(os.getpid())
    assert actual is not None

    queued_chats._update(queued.key, phase='creating', owner=os.getpid(), owner_created_at=actual)
    live_target = queued_chats.hydrate(queued)
    assert live_target.task_status == 'Starting'
    assert queued_chats.snapshot(queued.key)['phase'] == 'creating'

    blocked = queued_chats.execute(queued, 'fallback')
    assert blocked.uncertain and not blocked.retryable
    assert queued_chats.snapshot(queued.key)['phase'] == 'creating'

    queued_chats._update(queued.key, phase='creating', owner=os.getpid(), owner_created_at=actual - 3600.0)
    recovered_target = queued_chats.hydrate(queued)
    assert recovered_target.task_status == 'Needs attention'
    snap = queued_chats.snapshot(queued.key)
    assert snap['phase'] == 'uncertain'
    assert snap['owner'] is None
    assert snap['owner_created_at'] is None

    queued_chats._update(queued.key, phase='creating', owner=os.getpid(), owner_created_at=actual - 3600.0)
    result = queued_chats.execute(queued, 'fallback')
    assert result.uncertain and not result.retryable
    snap2 = queued_chats.snapshot(queued.key)
    assert snap2['phase'] == 'uncertain'
    assert snap2['owner'] is None
    assert snap2['owner_created_at'] is None


def test_legacy_tasks_schema_migrates_and_honors_null_owner_created_at(tmp_path, monkeypatch):
    import os
    import sqlite3

    monkeypatch.setenv('RECHARGE_AI_TASK_CONFIG_DIR', str(tmp_path / 'settings'))
    target = Target('new_chat', 'legacy', 'Legacy', provider='codex', new_chat={})
    db_path = tmp_path / 'settings' / 'new-chats.sqlite'
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE tasks (key TEXT PRIMARY KEY, phase TEXT NOT NULL, actual TEXT, completed TEXT NOT NULL DEFAULT '[]', detail TEXT NOT NULL DEFAULT '', owner INTEGER)")
        db.execute("INSERT INTO tasks VALUES (?,'creating',NULL,'[]','',?)", (target.key, os.getpid()))

    hydrated = queued_chats.hydrate(target)
    assert hydrated.task_status == 'Starting'
    snap = queued_chats.snapshot(target.key)
    assert snap['phase'] == 'creating'
    assert snap['owner'] == os.getpid()
    assert snap['owner_created_at'] is None
    assert snap['queued_at'] is None


def test_queued_at_persists_on_creation_and_migrates_legacy_db(tmp_path, monkeypatch):
    import sqlite3
    import time

    monkeypatch.setenv('RECHARGE_AI_TASK_CONFIG_DIR', str(tmp_path / 'settings'))
    monkeypatch.setattr(time, 'time', lambda: 12345.5)
    profile = tmp_path / 'codex'
    profile.mkdir()
    work = tmp_path / 'project'
    work.mkdir()
    target = queued_chats.queue_chat(NewChatRequest('codex', str(work), 'Initial', profile=str(profile))).target
    assert queued_chats.snapshot(target.key)['queued_at'] == 12345.5

    # Updating task lifecycle columns must preserve queued_at.
    queued_chats._update(target.key, phase='created', actual=Target('thread', 't1', 'New', instance=str(profile)))
    assert queued_chats.snapshot(target.key)['queued_at'] == 12345.5

    # Legacy database without queued_at migrates cleanly with NULL queued_at.
    legacy_dir = tmp_path / 'legacy-settings'
    legacy_dir.mkdir()
    monkeypatch.setenv('RECHARGE_AI_TASK_CONFIG_DIR', str(legacy_dir))
    legacy_db = legacy_dir / 'new-chats.sqlite'
    with sqlite3.connect(legacy_db) as db:
        db.execute("CREATE TABLE tasks (key TEXT PRIMARY KEY, phase TEXT NOT NULL, actual TEXT, completed TEXT NOT NULL DEFAULT '[]', detail TEXT NOT NULL DEFAULT '', owner INTEGER, owner_created_at REAL)")
        db.execute("INSERT INTO tasks VALUES ('k-legacy','queued',NULL,'[]','',NULL,NULL)")
    snap = queued_chats.snapshot('k-legacy')
    assert snap['phase'] == 'queued' and snap['queued_at'] is None
