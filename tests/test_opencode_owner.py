"""Running OpenCode CLI turns own their explicit session identities."""
import pytest

from recharge_ai_task import session_delivery
from recharge_ai_task.targets import Target


@pytest.mark.parametrize('command,session_id,expected', [
    ('run', 'ses_top', True), ('run', 'ses_other', False),
    ('attach', 'ses_top', True), ('attach', 'ses_other', False),
    ('api', 'ses_top', False),
])
def test_headless_and_attached_session_owners(tmp_path, monkeypatch, command, session_id, expected):
    target = Target('session', 'ses_top', 'Chat', provider='opencode', cwd=str(tmp_path))
    owner = session_delivery.psutil.Process().username()
    class Process:
        info = {'name': 'opencode'}
        def username(self): return owner
        def cmdline(self): return ['opencode', command, '--session', session_id]
        def cwd(self): return str(tmp_path)
    monkeypatch.setattr(session_delivery.psutil, 'process_iter', lambda *_: [Process()])
    assert session_delivery.active_session(target) is expected
