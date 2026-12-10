"""Named Muse attach references do not prove a different session owns the terminal."""
import pytest

from recharge_ai_task import session_delivery
from recharge_ai_task.targets import Target


@pytest.mark.parametrize('reference,expected', [
    ('11111111-2222-4333-8444-555555555555', True),
    ('99999999-2222-4333-8444-555555555555', False),
    ('Session Name', True),
])
def test_attach_owners_include_named_sessions(tmp_path, monkeypatch, reference, expected):
    target = Target('session', '11111111-2222-4333-8444-555555555555', 'Session Name',
                    provider='muse', cwd=str(tmp_path))
    owner = session_delivery.psutil.Process().username()
    class Process:
        info = {'name': 'muse'}
        def username(self): return owner
        def cmdline(self): return ['muse', 'attach', reference]
        def cwd(self): return str(tmp_path)
    monkeypatch.setattr(session_delivery.psutil, 'process_iter', lambda *_: [Process()])
    assert session_delivery.active_session(target) is expected
