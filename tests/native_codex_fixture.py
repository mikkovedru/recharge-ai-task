"""Offline app-server fixture; never points at a real Codex profile or starts a turn."""
from contextlib import contextmanager
import json
import os
import queue
import shutil
import subprocess
import threading
import time

import pytest


@contextmanager
def native_codex_server(profile):
    executable = shutil.which('codex')
    if not executable:
        pytest.skip('Codex CLI is not installed')
    process = subprocess.Popen([executable, 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, env=dict(os.environ, CODEX_HOME=str(profile)))
    messages = queue.Queue()
    def read():
        try:
            for line in process.stdout:
                messages.put(json.loads(line))
        except Exception as exc:
            messages.put(exc)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    counter = 0
    def call(method, params):
        nonlocal counter
        counter += 1
        process.stdin.write(json.dumps(dict(id=counter, method=method, params=params)) + '\n')
        process.stdin.flush()
        deadline = time.monotonic() + 15
        while True:
            item = messages.get(timeout=max(.001, deadline - time.monotonic()))
            if isinstance(item, Exception): raise item
            if item.get('id') == counter:
                assert 'error' not in item, item
                return item['result']
            assert time.monotonic() < deadline, method
    try:
        call('initialize', {'clientInfo': {'name': 'recharge-offline-test', 'version': '1'},
                            'capabilities': {'experimentalApi': True}})
        process.stdin.write('{"method":"initialized"}\n');process.stdin.flush()
        yield call
    finally:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill();process.wait(timeout=2)
        reader.join(timeout=2)
        process.stdin.close();process.stdout.close()
