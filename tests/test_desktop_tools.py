"""Exercise the replacement desktop wire protocol without sending real prompts."""
import json
import os
import socket
import struct
import sys
import threading

import pytest
from recharge_ai_task import desktop_tools, targets
from recharge_ai_task.codex_ipc import DesktopIPC, DeliveryUncertain


# The production router verifies Linux peer credentials and /proc identity.
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux app-tools sockets and peer credentials")


@pytest.fixture
def router(tmp_path, monkeypatch):
    directory = tmp_path / 'routers'
    directory.mkdir(mode=0o700)
    endpoint = directory / 'desktop.sock'
    real_path = desktop_tools.Path
    monkeypatch.setattr(desktop_tools, 'Path', lambda p: directory if str(p) == f'/tmp/codex-app-tools-{os.getuid()}' else real_path(p))
    monkeypatch.setattr(desktop_tools, '_peer_home', lambda pid: tmp_path)
    monkeypatch.setattr(targets, '_saved_goals', lambda home: {'paused': 'paused'})
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(endpoint))
    listener.listen()
    requests, errors = [], []
    response_thread = {'id': 'selected', 'hostId': 'local', 'kind': 'codex', 'status': {'type': 'idle'}}
    send_result = {'threadId': 'selected'}
    def peer():
        try:
            with listener.accept()[0] as connection:
                connection.settimeout(4)
                def read(n):
                    data = b''
                    while len(data) < n:
                        chunk = connection.recv(n - len(data))
                        if not chunk:
                            raise EOFError
                        data += chunk
                    return data
                while True:
                    try:
                        request = json.loads(read(struct.unpack('<I', read(4))[0]))
                    except EOFError:
                        break
                    requests.append(request)
                    if request['method'] == 'tools/list':
                        result = {'tools': [dict(namespace='codex_app', name=name) for name in ['read_thread', 'send_message_to_thread']]}
                    else:
                        params = request['params']
                        value = {'thread': response_thread} if params['tool'] == 'read_thread' else send_result
                        result = {'success': True, 'contentItems': [{'type': 'inputText', 'text': json.dumps(value)}]}
                    payload = json.dumps(dict(id=request['id'], jsonrpc='2.0', result=result)).encode()
                    frame = struct.pack('<I', len(payload)) + payload
                    connection.sendall(frame[:2])
                    connection.sendall(frame[2:])
        except Exception as exc:
            errors.append(exc)
        finally:
            listener.close()
    worker = threading.Thread(target=peer, daemon=True)
    worker.start()
    yield tmp_path, requests, response_thread, send_result
    worker.join(5)
    assert not worker.is_alive()
    assert not errors


def test_missing_legacy_socket_uses_exact_chat_tools(router):
    home, requests, _, _ = router
    with DesktopIPC(str(home / 'ipc/ipc.sock')) as desktop:
        owner = desktop.owner('selected')
        snapshot = desktop.status_snapshot('selected', owner)
        assert snapshot == dict(task={'type': 'idle'}, goal=None, goal_available=True, goal_current=False)
        desktop.send('selected', '继续 — continue', owner)
    calls = [r['params'] for r in requests if r['method'] == 'tools/call']
    assert all(c['arguments']['threadId'] == 'selected' and c['arguments']['hostId'] == 'local' for c in calls)
    assert calls[-1]['arguments'] == dict(threadId='selected', hostId='local', prompt='继续 — continue')
    assert all(c['arguments'].get('includeTurns') is False for c in calls[:-1])


@pytest.mark.parametrize('field,value', [('id', 'other'), ('hostId', 'remote'), ('kind', 'chatgpt'), ('status', {'type': 'future'})])
def test_rejects_wrong_chat_host_or_unknown_status(router, field, value):
    home, requests, metadata, _ = router
    metadata[field] = value
    with DesktopIPC(str(home / 'ipc/ipc.sock')) as desktop:
        with pytest.raises(ValueError):
            desktop.owner('selected')
    assert not any(r.get('params', {}).get('tool') == 'send_message_to_thread' for r in requests)


def test_bad_send_ack_is_uncertain_and_never_repeated(router):
    home, requests, _, ack = router
    ack.clear()
    with DesktopIPC(str(home / 'ipc/ipc.sock')) as desktop:
        with pytest.raises(DeliveryUncertain):
            desktop.send('selected', 'Continue', 'selected')
    assert sum(r.get('params', {}).get('tool') == 'send_message_to_thread' for r in requests) == 1


def test_discovery_uses_replacement_even_without_legacy_socket(router, monkeypatch):
    home, _, _, _ = router
    monkeypatch.setattr(targets, 'discover_homes', lambda: {home})
    monkeypatch.setattr(targets, 'discover_windows', lambda: [])
    monkeypatch.setattr(targets, 'daemon_socket_directory', lambda: home / 'no-daemon')
    monkeypatch.setattr(targets, '_saved_threads', lambda home: [{'id': 'selected', 'title': 'Selected'}])
    inventory = targets.discover_targets()
    target, = inventory.targets
    assert target.desktop_available is True
    assert target.task_status == 'Idle'
    assert target.endpoint == str(home / 'ipc/ipc.sock')


def test_persisted_goal_is_not_lost_when_metadata_omits_it(router):
    home, _, metadata, _ = router
    metadata['id'] = 'paused'
    with DesktopIPC(str(home / 'ipc/ipc.sock')) as desktop:
        snapshot = desktop.status_snapshot('paused', 'paused')
    assert snapshot['goal'] == 'paused'
    assert snapshot['goal_available'] is True


def test_wrong_profile_router_is_never_used(router, monkeypatch):
    home, requests, _, _ = router
    monkeypatch.setattr(desktop_tools, '_peer_home', lambda pid: home / 'other-profile')
    with pytest.raises(RuntimeError, match='not reachable'):
        with DesktopIPC(str(home / 'ipc/ipc.sock')):
            pytest.fail('Connected to another profile')
    assert requests == []


def test_private_directory_is_required(tmp_path, monkeypatch):
    directory = tmp_path / 'routers'
    directory.mkdir(mode=0o755)
    real_path = desktop_tools.Path
    monkeypatch.setattr(desktop_tools, 'Path', lambda p: directory if str(p) == f'/tmp/codex-app-tools-{os.getuid()}' else real_path(p))
    with pytest.raises(RuntimeError, match='private'):
        desktop_tools.DesktopTools(tmp_path, 1).connect()


def test_refused_stale_legacy_socket_uses_new_router(router):
    home, _, _, _ = router
    (home / 'ipc').mkdir()
    endpoint = str(home / 'ipc/ipc.sock')
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(endpoint)
    stale.close()
    with DesktopIPC(endpoint) as desktop:
        assert desktop.owner('selected') == 'selected'


@pytest.mark.parametrize('status,goal,manual,expected_skip', [
    ('idle', None, False, False),
    ('active', None, False, True),
    ('active', None, True, False),
    ('idle', 'paused', False, True),
    ('idle', 'complete', False, True),
])
def test_message_delivery_keeps_live_status_guards(router, monkeypatch, status, goal, manual, expected_skip):
    from recharge_ai_task import target_delivery, delivery_status
    home, requests, metadata, _ = router
    metadata['status'] = {'type': status}
    monkeypatch.setattr(targets, '_saved_goals', lambda home: {'selected': goal} if goal else {})
    monkeypatch.setattr(delivery_status, 'log_decision', lambda *args, **kwargs: None)
    target = targets.Target('thread', 'selected', 'Selected', instance=str(home),
        endpoint=str(home / 'ipc/ipc.sock'), send_prompt=True, send_goal=False)
    result, = target_delivery.deliver_targets([target], 'Continue', manual=manual)
    assert result.success, result.detail
    assert result.skipped is expected_skip
    assert sum(r.get('params', {}).get('tool') == 'send_message_to_thread' for r in requests) == (0 if expected_skip else 1)


def test_goal_recovery_without_daemon_uses_native_control_and_never_sends_prompt(router, monkeypatch):
    import sqlite3
    from recharge_ai_task import goal_control, desktop_goal, target_delivery, delivery_status
    home, requests, _, _ = router
    database = home / 'goals_1.sqlite'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE thread_goals (thread_id TEXT PRIMARY KEY,goal_id TEXT,objective TEXT,status TEXT,token_budget INTEGER,tokens_used INTEGER,time_used_seconds INTEGER,created_at_ms INTEGER,updated_at_ms INTEGER)')
        db.execute('INSERT INTO thread_goals VALUES (?,?,?,?,?,?,?,?,?)',
            ('selected', 'goal-original', 'Original objective', 'usage_limited', 200, 75, 123, 1123, 2456))
    def statuses(profile):
        assert profile == home
        with sqlite3.connect(database) as db:
            return dict(db.execute('SELECT thread_id,status FROM thread_goals'))
    monkeypatch.setattr(targets, '_saved_goals', statuses)
    monkeypatch.setattr(goal_control, 'daemon_socket_directory', lambda: home / 'no-daemon')
    monkeypatch.setattr(delivery_status, 'log_decision', lambda *args, **kwargs: None)
    native_calls = []
    def activate(target, expected, desktop):
        assert desktop.tools is not None
        assert target.id == expected['threadId'] == 'selected'
        assert expected['goalId'] == 'goal-original'
        native_calls.append(expected)
        with sqlite3.connect(database) as db:
            db.execute("UPDATE thread_goals SET status='active' WHERE thread_id='selected'")
    monkeypatch.setattr(desktop_goal, 'activate', activate)
    target = targets.Target('thread', 'selected', 'Selected', instance=str(home),
        endpoint=str(home / 'ipc/ipc.sock'), send_prompt=False, send_goal=True)
    result = target_delivery.recover_target(target, '', send_prompt=False, require_goal=True)
    assert result.success and not result.skipped, result.detail
    assert len(native_calls) == 1
    assert not any(r.get('params', {}).get('tool') == 'send_message_to_thread' for r in requests)
    with goal_control.NativeGoals(str(home)) as goals:
        after = goals.get('selected')
    assert after['status'] == 'active'
    assert all(after[k] == native_calls[0][k] for k in goal_control.GOAL_IDENTITY_FIELDS)
