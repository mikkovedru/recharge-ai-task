import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading

import pytest

from recharge_ai_task.codex_creation import CreationServer
from recharge_ai_task.codex_ipc import DeliveryUncertain


@pytest.fixture
def fake_server(tmp_path):
    binary = tmp_path / 'fake-codex'
    binary.write_text('''#!/usr/bin/env python3
import json, os, sys, time
for line in sys.stdin:
    request = json.loads(line)
    method = request.get('method')
    if method is None:
        assert request.get('id') == 'approval' and request.get('error', {}).get('code') == -32601
        continue
    if method == 'initialized': continue
    if 'id' not in request: continue
    if method == 'fixture/request':
        print(json.dumps({'id':'approval','method':'approval/request','params':{}}), flush=True)
    if method == 'fixture/error':
        result = {'error': {'message': 'fixture rejection'}}
    else:
        result = {'result': {'method': method, 'home': os.environ['CODEX_HOME'], 'params':request['params']}}
    print(json.dumps({'id': request['id'], **result}), flush=True)
if os.environ.get('CREATION_FIXTURE_HANG') == '1': time.sleep(60)
''')
    binary.chmod(0o755)
    return str(binary)


def test_initialization_profile_and_request_handling(tmp_path, fake_server):
    with CreationServer(tmp_path, executable=fake_server) as server:
        result = server.call('fixture/request', {'hello': 'world'})
        assert result == {'method': 'fixture/request', 'home': str(tmp_path), 'params': {'hello': 'world'}}
        with pytest.raises(RuntimeError, match='fixture rejection'):
            server.call('fixture/error', {})
        with pytest.raises(ValueError, match='cannot start'):
            server.call('turn/start', {})
        process = server.process
    assert process.poll() == 0


def test_shutdown_timeout_terminates_only_owned_process(tmp_path, fake_server, monkeypatch):
    monkeypatch.setenv('CREATION_FIXTURE_HANG', '1')
    process = None
    with pytest.raises(DeliveryUncertain, match='did not shut down cleanly'):
        with CreationServer(tmp_path, executable=fake_server, shutdown_timeout=.1) as server:
            process = server.process
    assert process.poll() is not None


@pytest.mark.parametrize('goal', [False, True])
def test_native_writer_handoff_without_model_turn(tmp_path, goal):
    if os.environ.get('RECHARGE_TEST_NATIVE_CODEX') != '1':
        pytest.skip('Set RECHARGE_TEST_NATIVE_CODEX=1 for the isolated installed Codex protocol check')
    binary = shutil.which('codex')
    if not binary:
        pytest.skip('Codex CLI is not installed')
    home = tmp_path / 'home'
    home.mkdir()
    work = tmp_path / 'work'
    work.mkdir()
    with CreationServer(home, executable=binary) as creator:
        project = creator.call('project/create', {'name': 'Fixture', 'roots': [{'path': str(work)}],
                               'idempotencyKey': 'fixture-project'})['project']
        thread = creator.call('thread/start', {'cwd': str(work), 'projectId': project['id']})['thread']
        tid = thread['id']
        if goal:
            creator.call('thread/goal/set', {'threadId': tid, 'objective': 'Fixture objective',
                         'status': 'paused', 'origin': 'user'})
            assert creator.get(tid)['status'] == 'paused'
        else:
            creator.call('thread/name/set', {'threadId': tid, 'name': 'Fixture'})
        assert Path(thread['path']).is_file()
    # An independent server must be able to acquire the writer immediately.
    proc = subprocess.Popen([binary, 'app-server'], env={**os.environ, 'CODEX_HOME': str(home)},
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    messages = queue.Queue()
    def read():
        for line in proc.stdout:
            messages.put(json.loads(line))
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    def call(number, method, params):
        proc.stdin.write(json.dumps({'id': number, 'method': method, 'params': params}) + '\n')
        proc.stdin.flush()
        while True:
            message = messages.get(timeout=15)
            if message.get('id') == number:
                assert 'error' not in message, message
                return message['result']
    try:
        call(1, 'initialize', {'clientInfo': {'name': 'recharge-test', 'version': '1'},
                               'capabilities': {'experimentalApi': True}})
        proc.stdin.write('{"method":"initialized"}\n')
        proc.stdin.flush()
        reopened = call(2, 'thread/resume', {'threadId': tid})['thread']
        assert reopened['id'] == tid
        assert reopened['projectId'] == project['id']
        if goal:
            assert call(3, 'thread/goal/get', {'threadId': tid})['goal']['status'] == 'paused'
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        reader.join(timeout=1)
        proc.stdout.close()
