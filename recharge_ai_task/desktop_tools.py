"""Compatibility with the desktop app-tools router introduced in December 2026."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import struct
import time
import uuid

from .codex_ipc import DeliveryUncertain, _snapshot_status_fields


def _peer_home(pid):
    """Read only profile identity from the same-user desktop peer."""
    process = Path('/proc') / str(pid)
    if process.stat().st_uid != os.getuid() or (process / 'exe').resolve().name.lower() not in {'chatgpt', 'codex'}:
        raise RuntimeError('App-tools peer is not a same-user Codex desktop')
    values = (process / 'environ').read_bytes().split(b'\0')
    value = next((v.split(b'=', 1)[1] for v in values if v.startswith(b'CODEX_HOME=')), None)
    return Path(os.fsdecode(value)).resolve() if value else (Path.home() / '.codex').resolve()


class DesktopTools:
    def __init__(self, home, timeout):
        self.home = Path(home).resolve()
        self.timeout = timeout
        self.socket = None

    def connect(self):
        directory = Path(f'/tmp/codex-app-tools-{os.getuid()}')
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError('App-tools directory must be private and owned by the current user')
        deadline = time.monotonic() + self.timeout
        for endpoint in sorted(directory.glob('*.sock')):
            connection = None
            ready = False
            try:
                info = endpoint.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Desktop app-tools discovery timed out')
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.settimeout(remaining)
                connection.connect(str(endpoint))
                pid, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid() or _peer_home(pid) != self.home:
                    continue
                self.socket = connection
                catalog = self.request('tools/list', {'threadStartKind': 'all'})
                tools = {(t.get('namespace'), t.get('name')) for t in catalog.get('tools', [])}
                if not {('codex_app', 'read_thread'), ('codex_app', 'send_message_to_thread')} <= tools:
                    raise RuntimeError('Desktop app-tools lacks chat metadata or message delivery')
                ready = True
                return self
            except (FileNotFoundError, ConnectionRefusedError):
                continue
            finally:
                if connection is not None and not ready:
                    connection.close()
                    if self.socket is connection:
                        self.socket = None
        raise ConnectionRefusedError('No desktop app-tools router for the selected Codex profile')

    def request(self, method, params):
        request_id = str(uuid.uuid4())
        payload = json.dumps(dict(id=request_id, jsonrpc='2.0', method=method, params=params)).encode()
        self.socket.sendall(struct.pack('<I', len(payload)) + payload)
        deadline = time.monotonic() + self.timeout
        def read(size):
            data = bytearray()
            while len(data) < size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Desktop app-tools response timed out')
                self.socket.settimeout(remaining)
                chunk = self.socket.recv(size - len(data))
                if not chunk:
                    raise ConnectionError('Desktop app-tools disconnected')
                data.extend(chunk)
            return bytes(data)
        while True:
            size = struct.unpack('<I', read(4))[0]
            if not 0 < size <= 8 * 1024 * 1024:
                raise ValueError('Invalid desktop app-tools frame size')
            response = json.loads(read(size))
            if not isinstance(response, dict):
                raise ValueError('Invalid desktop app-tools response')
            if response.get('id') != request_id:
                continue
            if 'error' in response:
                raise RuntimeError('Desktop app-tools request failed: ' + str(response['error'].get('message', 'unknown error')))
            result = response.get('result')
            if not isinstance(result, dict):
                raise ValueError('Invalid desktop app-tools result')
            return result

    def call(self, tool, thread_id, arguments):
        result = self.request('tools/call', dict(arguments=arguments, callerSource='codex',
            callId=str(uuid.uuid4()), namespace='codex_app', threadId=thread_id,
            tool=tool, turnId='recharge-ai-task-' + str(uuid.uuid4()), hostId='local'))
        if result.get('success') is not True:
            raise RuntimeError('Desktop did not accept ' + tool)
        items = result.get('contentItems', [])
        if len(items) != 1 or items[0].get('type') != 'inputText':
            raise ValueError('Invalid desktop chat acknowledgement')
        value = json.loads(items[0]['text'])
        if not isinstance(value, dict):
            raise ValueError('Invalid desktop chat metadata')
        return value

    def metadata(self, thread_id):
        result = self.call('read_thread', thread_id, dict(threadId=thread_id, hostId='local', includeTurns=False))
        thread = result.get('thread')
        if (not isinstance(thread, dict) or thread.get('id') != thread_id or
                thread.get('hostId') != 'local' or thread.get('kind') != 'codex'):
            raise ValueError('Desktop returned a different chat or host')
        task = thread.get('status')
        if not isinstance(task, dict):
            raise ValueError('Desktop returned an unsupported task status')
        thread['status'] = _snapshot_status_fields({'threadRuntimeStatus': task}, result.get('schemaVersion'))['task']
        return thread

    def status_snapshot(self, thread_id, owner):
        if owner != thread_id:
            raise ValueError('Desktop chat identity changed')
        thread = self.metadata(thread_id)
        # Goal data is not exposed by read_thread. Retain the persisted Goal
        # guard rather than treating an omitted field as proof of no Goal.
        from .targets import _saved_goals
        goals = _saved_goals(self.home)
        goal = goals.get(thread_id) if goals is not None else None
        return dict(task=thread['status'], goal=goal, goal_available=goals is not None, goal_current=goal is not None)

    def send(self, thread_id, text, owner):
        if owner != thread_id:
            raise ValueError('Desktop chat identity changed')
        try:
            result = self.call('send_message_to_thread', thread_id,
                dict(threadId=thread_id, hostId='local', prompt=text))
            acknowledged = result.get('threadId') or result.get('thread', {}).get('id')
            if acknowledged != thread_id:
                raise ValueError('Desktop did not acknowledge the selected chat')
            return result
        except Exception as exc:
            raise DeliveryUncertain('Desktop message delivery was not confirmed; check this chat before retrying') from exc
