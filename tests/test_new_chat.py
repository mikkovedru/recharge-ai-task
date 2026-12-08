"""Fresh chat creation must not inherit saved sessions or report uncertain sends as success."""
from copy import deepcopy
import os
from pathlib import Path

import pytest

from recharge_ai_task import new_chat, goal_control, target_delivery
from recharge_ai_task.config import AppConfig
from recharge_ai_task.new_chat import NewChatRequest, NewChatError


@pytest.mark.parametrize('provider', ['claude', 'muse', 'gemini', 'opencode'])
def test_fresh_terminal_launch_uses_selected_project_and_no_saved_resume(provider, tmp_path, monkeypatch):
    project = tmp_path / 'project with spaces'
    project.mkdir()
    prompt = '--resume old; $(touch bad)\nПривет'
    AppConfig(**{provider + '_args': ['--resume', 'old'], provider + '_path': '/custom/' + provider}).save()
    for module, name in [('quota', 'discover_codex'), ('claude', 'discover_claude'), ('muse', 'discover_muse'),
                         ('google_ai', 'discover_google_cli'), ('opencode', 'discover_opencode')]:
        imported = __import__('recharge_ai_task.' + module, fromlist=[name])
        monkeypatch.setattr(imported, name, lambda *args: '/custom/provider')
    calls = []
    monkeypatch.setattr(new_chat, '_launch_terminal', lambda args, cwd, env: calls.append((args, cwd, env)))
    result = new_chat.start_chat(NewChatRequest(provider, str(project), message=prompt))
    wrapped, cwd, env = calls[0]
    args = ['/custom/provider', *wrapped[wrapped.index('--') + 1:]]
    assert wrapped[wrapped.index('run') + 1:wrapped.index('--')] == ['--provider', provider, '--no-goal', '--' + provider, '/custom/provider']
    assert Path(env['PYTHONPATH'].split(os.pathsep)[0]).is_dir()
    assert cwd == str(project.resolve())
    assert args[0] == '/custom/provider'
    assert 'old' not in args and '--resume' not in args
    if provider == 'claude':
        assert args[1] == '--session-id' and args[-2:] == ['--', prompt]
    elif provider in ('codex', 'muse'):
        assert args[-2:] == ['--', prompt]
    elif provider == 'gemini':
        assert args[-1] == '-i=' + prompt
    else:
        assert args[-1] == '--prompt=' + prompt
    assert result.target is None and 'Launched' in result.detail and 'acceptance' in result.detail
    from recharge_ai_task import cli
    parsed = []
    monkeypatch.setattr(cli, 'run_wrapper', lambda config: parsed.append(config) or 0)
    assert cli.main(wrapped[wrapped.index('run'):]) == 0
    assert parsed[0].provider == provider and not parsed[0].goal_mode
    assert getattr(parsed[0], provider + '_args') == args[1:]


@pytest.mark.parametrize('mode', ['message', 'goal', 'both'])
def test_antigravity_native_chat_creation_supports_project_and_goal(mode, tmp_path, monkeypatch):
    import json, sys, uuid

    project = tmp_path / 'ag-project'
    project.mkdir()
    cid = str(uuid.uuid4())
    message = 'Initial detail' if mode != 'goal' else ''
    goal = 'Ship the feature' if mode != 'message' else ''
    expected_prompt = (
        f'/goal {goal}\n\n{message}' if mode == 'both' else
        f'/goal {goal}' if mode == 'goal' else
        message
    )
    fake_agy = tmp_path / 'agy'
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        f"assert args == ['--project', 'proj-123', '--output-format', 'stream-json', '--print=' + {expected_prompt!r}], args\n"
        f"print(json.dumps({{'event': 'init', 'conversation_id': {cid!r}}}), flush=True)\n"
        f"print(json.dumps({{'event': 'step_update', 'step_update': {{'conversation_id': {cid!r}, 'step_index': 0, 'state': 'DONE', 'step_type': 'user_input'}}}}), flush=True)\n",
        encoding='utf-8',
    )
    fake_agy.chmod(0o755)
    AppConfig(antigravity_path=str(fake_agy), antigravity_args=['--conversation', 'old']).save()

    req = NewChatRequest('antigravity', str(project), message=message, goal=goal,
                         project_id='proj-123', project_name='My AG Project')
    cmd = new_chat.terminal_command(req, AppConfig.load())
    assert cmd == [str(fake_agy), '--project', 'proj-123', '-i=' + expected_prompt]

    allocated = []
    result = new_chat.start_chat(req, allocated=allocated.append)
    assert len(allocated) == 1 and allocated[0].id == cid
    assert result.target is not None
    assert result.target.id == cid
    assert result.target.provider == 'antigravity'
    assert result.target.project_name == 'My AG Project'
    assert result.target.goal_status == ('Active' if goal else 'No goal')


@pytest.mark.parametrize('values', [
    {'provider': 'unknown'}, {'cwd': ''}, {'cwd': '/missing-project'},
    {'message': ''}, {'message': '   '}, {'message': 'a\0b'},
    {'provider': 'claude', 'goal': 'Native goal'},
    {'profile': '/missing-profile'},
])
def test_invalid_requests_never_launch(values, tmp_path, monkeypatch):
    monkeypatch.setattr(new_chat, '_create_codex', lambda *args: pytest.fail('Created invalid chat'))
    monkeypatch.setattr(new_chat, '_launch_terminal', lambda *args: pytest.fail('Launched invalid chat'))
    fields = dict(provider='codex', cwd=str(tmp_path), message='Hello', profile=str(tmp_path))
    fields.update(values)
    with pytest.raises(ValueError):
        new_chat.start_chat(NewChatRequest(**fields))


def codex_fixture(monkeypatch, tmp_path):
    calls = []
    class Goals:
        def __init__(self, home, *, experimental=False):
            assert home == str(tmp_path) and experimental
            self.server = self
            self.goal = None
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def call(self, method, params):
            calls.append((method, deepcopy(params)))
            if method == 'thread/start':
                rollout = tmp_path / 'fixture.jsonl'
                rollout.write_text('{}\n')
                return {'thread': {'id': 'fresh-id', 'cwd': str(tmp_path), 'path': str(rollout)}}
            assert method == 'thread/goal/set'
            self.goal = dict(params)
            return {'goal': self.goal}
        def get(self, identity):
            assert identity == 'fresh-id'
            return self.goal
    monkeypatch.setattr(goal_control, 'NativeGoals', Goals)
    from recharge_ai_task import codex_creation
    monkeypatch.setattr(codex_creation, 'CreationServer', lambda home: Goals(home, experimental=True))
    def recover(target, text, **kwargs):
        calls.append(('recover', (target, text, kwargs)))
        return target_delivery.DeliveryResult(target, True, 'Native activation verified')
    monkeypatch.setattr(target_delivery, 'recover_target', recover)
    monkeypatch.setattr(target_delivery, '_send_thread', lambda target, text: calls.append(('message', (target, text))))
    return calls


@pytest.mark.parametrize('mode', ['goal', 'both'])
def test_codex_creates_goal_paused_before_native_activation(mode, tmp_path, monkeypatch):
    calls = codex_fixture(monkeypatch, tmp_path)
    message = 'Initial message' if mode in ('message', 'both') else ''
    goal = 'Native objective' if mode in ('goal', 'both') else ''
    result = new_chat.start_chat(NewChatRequest('codex', str(tmp_path), message, goal, str(tmp_path)))
    assert result.target.id == 'fresh-id' and result.target.cwd == str(tmp_path)
    assert result.target.instance == str(tmp_path)
    assert result.target.signal_actions() == (False, False)  # No automatic monitoring opt-in.
    assert calls[0] == ('thread/start', {'cwd': str(tmp_path)})
    if goal:
        assert calls[1] == ('thread/goal/set', {'threadId': 'fresh-id', 'objective': goal, 'status': 'paused', 'origin': 'user'})
        assert calls[2][0] == 'recover'
        target, text, flags = calls[2][1]
        assert text == message and flags == dict(manual=True, require_goal=True, send_prompt=bool(message))
    else:
        assert calls[1][0] == 'message' and calls[1][1][1] == message
    assert len(calls) == (3 if goal else 2)


def test_created_chat_is_retained_when_delivery_uncertain(tmp_path, monkeypatch):
    codex_fixture(monkeypatch, tmp_path)
    def fail(*args, **kwargs): raise TimeoutError('Lost acknowledgement')
    monkeypatch.setattr(target_delivery, 'recover_target', fail)
    with pytest.raises(NewChatError) as caught:
        new_chat.start_chat(NewChatRequest('codex', str(tmp_path), 'Hello', 'Objective', str(tmp_path)))
    assert caught.value.attempted and caught.value.target.id == 'fresh-id'
    assert 'before sending again' in str(caught.value)


def test_uncertain_thread_start_is_not_safe_to_repeat(tmp_path, monkeypatch):
    codex_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(goal_control.NativeGoals, 'call', lambda *args: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(NewChatError) as caught:
        new_chat.start_chat(NewChatRequest('codex', str(tmp_path), 'Hello', 'Objective', str(tmp_path)))
    assert caught.value.attempted and caught.value.target is None


def test_goal_not_confirmed_does_not_send_message(tmp_path, monkeypatch):
    calls = codex_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(goal_control.NativeGoals, 'get', lambda *args: None)
    with pytest.raises(NewChatError) as caught:
        new_chat.start_chat(NewChatRequest('codex', str(tmp_path), 'Hello', 'Objective', str(tmp_path)))
    assert caught.value.target.id == 'fresh-id'
    assert all(call[0] not in ('recover', 'message') for call in calls)


def test_terminal_argument_vectors_preserve_text_and_cwd(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(new_chat.sys, 'platform', 'linux')
    monkeypatch.setattr(new_chat.shutil, 'which', lambda name: '/usr/bin/gnome-terminal' if name == 'gnome-terminal' else None)
    monkeypatch.setattr(new_chat.subprocess, 'Popen', lambda args, **kwargs: calls.append((args, kwargs)))
    new_chat._launch_terminal(['/provider', '--', 'line one\nline two; $HOME'], str(tmp_path), {'FIXTURE': '1'})
    assert calls[0][0] == ['/usr/bin/gnome-terminal', '--', '/provider', '--', 'line one\nline two; $HOME']
    assert calls[0][1]['cwd'] == str(tmp_path) and 'shell' not in calls[0][1]


def test_goal_requires_durable_rollout_before_desktop_navigation(tmp_path, monkeypatch):
    calls = codex_fixture(monkeypatch, tmp_path)
    original = goal_control.NativeGoals.call
    def without_rollout(self, method, params):
        result = original(self, method, params)
        if method == 'thread/start':
            Path(result['thread']['path']).unlink()
        return result
    monkeypatch.setattr(goal_control.NativeGoals, 'call', without_rollout)
    with pytest.raises(NewChatError, match='not persisted'):
        new_chat.start_chat(NewChatRequest('codex', str(tmp_path), 'Hello', 'Objective', str(tmp_path)))
    assert all(call[0] != 'recover' for call in calls)


@pytest.mark.skipif(__import__('os').environ.get('RECHARGE_AI_TASK_NATIVE_CODEX_TESTS') != '1',
                    reason='Opt-in offline native Codex schema/persistence integration')
def test_native_paused_goal_persists_without_a_model_turn(tmp_path):
    from native_codex_fixture import native_codex_server
    with native_codex_server(tmp_path) as call:
        thread = call('thread/start', {'cwd': str(tmp_path)})['thread']
        goal = call('thread/goal/set', {'threadId': thread['id'], 'objective': 'Offline fixture; do not run',
                                       'status': 'paused', 'origin': 'user'})['goal']
        assert goal['status'] == 'paused' and goal['tokensUsed'] == 0
        assert Path(thread['path']).is_file()
    with native_codex_server(tmp_path) as call:
        resumed = call('thread/resume', {'threadId': thread['id']})['thread']
        assert resumed['id'] == thread['id'] and resumed['cwd'] == str(tmp_path)
        assert resumed.get('turns', []) == []
        goal = call('thread/goal/get', {'threadId': thread['id']})['goal']
        assert goal['status'] == 'paused' and goal['tokensUsed'] == 0
