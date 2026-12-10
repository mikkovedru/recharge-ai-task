"""Project identities are independent of chat folders and survive empty histories."""
from copy import deepcopy
import json
from pathlib import Path

import pytest
from recharge_ai_task import projects, new_chat, goal_control, target_delivery
from recharge_ai_task.projects import ProjectRequest, create_project, load_projects
from recharge_ai_task.targets import Target


def native_fixture(monkeypatch, tmp_path):
    calls = []
    saved = {}
    def record(identity='p', name='Named project', roots=None):
        return {'id': identity, 'name': name, 'roots': [{'path': root} for root in (roots or [str(tmp_path)])]}
    class Server:
        def __init__(self, home, *, experimental=False):
            assert home == str(tmp_path.resolve()) and experimental
            self.server = self
            self.goal = None
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def call(self, method, params):
            calls.append((method, deepcopy(params)))
            if method == 'project/list': return {'data': [record()], 'nextCursor': None}
            if method == 'project/read': return {'project': record(params['projectId'])}
            if method in ('project/create', 'project/import'):
                saved.setdefault(params['idempotencyKey'], record('created', params['name'], [r['path'] for r in params['roots']]))
                return {'project': saved[params['idempotencyKey']]}
            if method == 'thread/start':
                return {'thread': {'id': 'new-thread', 'cwd': params['cwd'], 'projectId': params.get('projectId'),
                                    'path': str(tmp_path / 'rollout.jsonl')}}
            if method == 'thread/name/set':
                (tmp_path / 'rollout.jsonl').write_text('{}\n')
                return {}
            if method == 'thread/goal/set':
                (tmp_path / 'rollout.jsonl').write_text('{}\n')
                self.goal = params
                return {'goal': params}
            raise AssertionError(method)
        def get(self, identity): return self.goal
    monkeypatch.setattr(projects, 'NativeGoals', Server)
    monkeypatch.setattr(goal_control, 'NativeGoals', Server)
    from recharge_ai_task import codex_creation
    monkeypatch.setattr(codex_creation, 'CreationServer', lambda home: Server(home, experimental=True))
    return calls, Server, record


def test_native_catalog_contains_empty_projects_not_only_target_folders(tmp_path, monkeypatch):
    calls, _, _ = native_fixture(monkeypatch, tmp_path)
    catalog = load_projects('codex', str(tmp_path), targets=[])
    assert len(catalog.projects) == 1 and not catalog.notice
    assert catalog.projects[0].name == 'Named project' and catalog.projects[0].id == 'p'
    assert calls == [('project/list', {'limit': 100, 'cursor': None})]


def test_equal_roots_do_not_merge_projects_and_pagination_is_preserved(tmp_path, monkeypatch):
    calls, server, record = native_fixture(monkeypatch, tmp_path)
    def pages(self, method, params):
        calls.append(params)
        return {'data': [record('second' if params['cursor'] else 'first')],
                'nextCursor': None if params['cursor'] else 'next'}
    monkeypatch.setattr(server, 'call', pages)
    catalog = load_projects('codex', str(tmp_path))
    assert [p.id for p in catalog.projects] == ['first', 'second']
    assert calls[1]['cursor'] == 'next'


def test_failed_native_discovery_retains_saved_legacy_projects_and_notice(tmp_path, monkeypatch):
    native_fixture(monkeypatch, tmp_path)
    (tmp_path / '.codex-global-state.json').write_text(json.dumps({'local-projects': {
        'old': {'name': 'Project without chats', 'rootPaths': [str(tmp_path)]}}}))
    monkeypatch.setattr(projects.NativeGoals, '__enter__', lambda *_: (_ for _ in ()).throw(RuntimeError('Daemon unavailable')))
    result = load_projects('codex', str(tmp_path))
    assert result.projects[0].id == 'old' and result.projects[0].legacy
    assert 'Daemon unavailable' in result.notice


def test_legacy_selection_imports_with_desktop_key_then_reuses_native_identity(tmp_path, monkeypatch):
    calls, server, _ = native_fixture(monkeypatch, tmp_path)
    (tmp_path / '.codex-global-state.json').write_text(json.dumps({'local-projects': {
        'old': {'name': 'Legacy name', 'rootPaths': [str(tmp_path)]}}}))
    with server(str(tmp_path), experimental=True) as connection:
        first = projects.resolve_project(connection, 'old', str(tmp_path), legacy=True)
        second = projects.resolve_project(connection, 'old', str(tmp_path), legacy=True)
    assert first.id == second.id == 'created'
    imports = [params for method, params in calls if method == 'project/import']
    assert imports == [{'idempotencyKey': 'old', 'name': 'Legacy name', 'roots': [{'path': str(tmp_path)}]}]
    assert all('threads' not in p for p in imports)  # Existing chat memberships are not moved.
    assert calls[-1] == ('project/read', {'projectId': 'created'})


def test_native_creation_is_idempotent_and_can_create_missing_folder(tmp_path, monkeypatch):
    calls, _, _ = native_fixture(monkeypatch, tmp_path)
    folder = tmp_path / 'New project' / 'source'
    request = ProjectRequest('codex', 'A friendly name', str(folder), str(tmp_path), create_folder=True)
    first, second = create_project(request), create_project(request)
    assert first == second and folder.is_dir()
    params = [p for method, p in calls if method == 'project/create']
    assert params[0] == params[1]
    assert first.name == 'A friendly name' and first.roots == (str(folder),)


@pytest.mark.parametrize('provider', ['claude', 'muse', 'gemini', 'antigravity', 'opencode'])
def test_directory_workspaces_are_named_persistent_and_provider_scoped(tmp_path, provider):
    request = ProjectRequest(provider, 'Workspace name', str(tmp_path))
    created = create_project(request)
    assert create_project(request) == created
    known = Target('session', 'one', 'A chat', provider=provider, cwd=str(tmp_path), project_name='Other caption')
    loaded = load_projects(provider, targets=[known]).projects
    assert loaded == (created,)
    other = next(p for p in ('claude', 'muse') if p != provider)
    assert not load_projects(other).projects


@pytest.mark.parametrize('changes', [dict(name=' '), dict(cwd=''), dict(cwd='/missing-folder'),
                                      dict(name='a\0b'), dict(provider='unknown')])
def test_invalid_project_does_not_create_any_directory(tmp_path, changes):
    fields = dict(provider='claude', name='Project', cwd=str(tmp_path / 'new'), create_folder=True)
    fields.update(changes)
    if changes == dict(cwd='/missing-folder'): fields['create_folder'] = False
    with pytest.raises(ValueError): create_project(ProjectRequest(**fields))
    assert not (tmp_path / 'new').exists()


@pytest.mark.parametrize('mode', ['message', 'goal', 'both'])
def test_native_chat_keeps_exact_project_and_persists_before_delivery(tmp_path, monkeypatch, mode):
    calls, _, _ = native_fixture(monkeypatch, tmp_path)
    message = 'Initial text\nMore detail' if mode != 'goal' else ''
    goal = 'Objective' if mode != 'message' else ''
    sent = []
    monkeypatch.setattr(target_delivery, '_send_thread', lambda target, text: sent.append((target, text)))
    monkeypatch.setattr(target_delivery, 'recover_target', lambda target, text, **kw:
        sent.append((target, text)) or target_delivery.DeliveryResult(target, True, 'Confirmed'))
    result = new_chat.start_chat(new_chat.NewChatRequest('codex', str(tmp_path), message, goal, str(tmp_path), project_id='p'))
    assert calls[:2] == [('project/read', {'projectId': 'p'}),
                         ('thread/start', {'cwd': str(tmp_path), 'projectId': 'p'})]
    assert result.target.project_name == 'Named project'
    assert sent[0][0].id == 'new-thread' and sent[0][1] == message
    assert (tmp_path / 'rollout.jsonl').is_file()
    if mode == 'message':
        assert calls[2] == ('thread/name/set', {'threadId': 'new-thread', 'name': 'Initial text'})


def test_wrong_project_is_not_treated_as_success(tmp_path, monkeypatch):
    _, server, _ = native_fixture(monkeypatch, tmp_path)
    original = server.call
    def wrong(self, method, params):
        result = original(self, method, params)
        if method == 'thread/start': result['thread']['projectId'] = 'another-project'
        return result
    monkeypatch.setattr(server, 'call', wrong)
    monkeypatch.setattr(target_delivery, '_send_thread', lambda *args: pytest.fail('Sent to wrong project'))
    with pytest.raises(new_chat.NewChatError, match='not assign'):
        new_chat.start_chat(new_chat.NewChatRequest('codex', str(tmp_path), 'Message', profile=str(tmp_path), project_id='p'))


@pytest.mark.skipif(__import__('os').environ.get('RECHARGE_AI_TASK_NATIVE_CODEX_TESTS') != '1',
                    reason='Opt-in offline native Codex project integration')
def test_native_project_import_and_chat_membership_survive_restart(tmp_path):
    from native_codex_fixture import native_codex_server
    params = {'name': 'Project without chats', 'roots': [{'path': str(tmp_path)}], 'idempotencyKey': 'fixture-legacy-id'}
    with native_codex_server(tmp_path) as call:
        imported = call('project/import', params)['project']
        assert call('project/import', params)['project']['id'] == imported['id']
        created = call('project/create', {**params, 'name': 'New named project', 'idempotencyKey': 'fixture-new'})['project']
        assert {p['id'] for p in call('project/list', {})['data']} == {imported['id'], created['id']}
        thread = call('thread/start', {'cwd': str(tmp_path), 'projectId': created['id']})['thread']
        assert thread['projectId'] == created['id']
        call('thread/name/set', {'threadId': thread['id'], 'name': 'Initial message title'})
        assert Path(thread['path']).is_file()
    with native_codex_server(tmp_path) as call:
        assert call('project/import', params)['project']['id'] == imported['id']
        resumed = call('thread/resume', {'threadId': thread['id']})['thread']
        assert resumed['projectId'] == created['id'] and resumed.get('turns', []) == []
        assert resumed['name'] == 'Initial message title'
        assert len(call('project/list', {})['data']) == 2


def test_separate_creation_requests_have_distinct_operation_ids(tmp_path):
    first = ProjectRequest('claude', 'Same name', str(tmp_path))
    second = ProjectRequest('claude', 'Same name', str(tmp_path))
    assert first.operation_id != second.operation_id
    assert create_project(first).id != create_project(second).id


def test_corrupt_legacy_metadata_does_not_hide_native_projects(tmp_path, monkeypatch):
    native_fixture(monkeypatch, tmp_path)
    (tmp_path / '.codex-global-state.json').write_text('{partial')
    result = load_projects('codex', str(tmp_path))
    assert result.projects[0].id == 'p'
    assert 'Could not read saved desktop projects' in result.notice


def test_muse_projects_derived_from_discovered_sessions(tmp_path, monkeypatch):
    from recharge_ai_task.session_catalog import Inventory
    repo = tmp_path / 'muse-workspace'
    repo.mkdir()
    found = Target('session', '11111111-2222-3333-4444-555555555555', 'Chat',
                   provider='muse', cwd=str(repo), project_name='muse-workspace')
    monkeypatch.setattr('recharge_ai_task.session_catalog.discover_sessions',
                        lambda provider: Inventory([found]))
    loaded = load_projects('muse').projects
    assert [(p.name, p.roots) for p in loaded] == [('muse-workspace', (str(repo),))]


def test_opencode_session_directories_keep_distinct_project_ids(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3

    home = tmp_path / 'opencode'
    home.mkdir()
    monkeypatch.setenv('OPENCODE_DATA_HOME', str(home))
    roots = [tmp_path / name for name in ('worktree', 'moved', 'another-folder')]
    for root in roots:
        root.mkdir()
    with closing(sqlite3.connect(home / 'opencode.db')) as db, db:
        db.execute('CREATE TABLE project (id TEXT, worktree TEXT, name TEXT)')
        db.execute('INSERT INTO project VALUES (?, ?, ?)', ('p1', str(roots[0]), 'Workspace'))
        db.execute('CREATE TABLE session_v2 (project_id TEXT, directory TEXT)')
        db.executemany('INSERT INTO session_v2 VALUES (?, ?)', [('p1', str(root)) for root in roots[1:]])
    loaded = load_projects('opencode').projects
    by_id = {project.id: project for project in loaded}
    assert len(loaded) == len(by_id) == 3
    assert by_id['opencode:p1'].roots == (str(roots[0]),)
    assert {root for project in by_id.values() for root in project.roots} == {str(root) for root in roots}
