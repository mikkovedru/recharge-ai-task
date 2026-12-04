"""Project captions retain workspace context without assigning chat membership."""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3

import pytest
from recharge_ai_task.project_context import project_label, target_caption, context_detail, saved_workspace_names, workspace_name
from recharge_ai_task.targets import Target
from recharge_ai_task import targets


@pytest.mark.parametrize('values,expected', [
    ({'project_name':'Native name','workspace_name':'Folder name','cwd':'/work/repo'},'Native name'),
    ({'project_name':'','workspace_name':'Friendly workspace','cwd':'/work/repo'},'Friendly workspace'),
    ({'cwd':'/work/repo/'},'repo'),
    ({'cwd':r'C:\work\Windows project'},'Windows project'),
    ({'cwd':'/'},'/'),
    ({'project_name':None,'workspace_name':None,'cwd':None},'Project unavailable'),
    ({},'Project unavailable'),
])
def test_title_context_fallbacks_do_not_change_membership(values,expected):
    target=Target('thread','a','A <chat>',**values)
    before=target.to_dict()
    assert project_label(target)==expected
    assert target_caption(target)==expected+' · A <chat>'
    assert target.to_dict()==before


def catalog(home, projects, roots):
    with sqlite3.connect(home/'state_5.sqlite') as db:
        db.execute('create table projects(id text,name text)')
        db.execute('create table project_roots(project_id text,position integer,path text)')
        db.executemany('insert into projects values (?,?)',projects)
        db.executemany('insert into project_roots values (?,0,?)',roots)


def test_missing_chat_assignments_can_still_use_named_workspace_roots(tmp_path):
    work=tmp_path/'work';work.mkdir()
    catalog(tmp_path,[('p','Friendly project')],[('p',str(work))])
    before=(tmp_path/'state_5.sqlite').read_bytes()
    roots=saved_workspace_names(tmp_path)
    assert workspace_name(str(work),roots)=='Friendly project'
    target=Target('thread','unassigned','Title',cwd=str(work),workspace_name=workspace_name(str(work),roots))
    assert target.project_name=='' and target_caption(target)=='Friendly project · Title'
    assert 'membership is not inferred' in context_detail(target)
    assert (tmp_path/'state_5.sqlite').read_bytes()==before


def test_ambiguous_closest_root_uses_folder_not_arbitrary_project(tmp_path):
    work=tmp_path/'repo';work.mkdir()
    catalog(tmp_path,[('p','First'),('q','Second'),('parent','Broad project')],
            [('p',str(work)),('q',str(work)),('parent',str(tmp_path))])
    roots=saved_workspace_names(tmp_path)
    assert workspace_name(str(work),roots)==''
    assert project_label(Target('thread','a','Chat',cwd=str(work),workspace_name=workspace_name(str(work),roots)))=='repo'


def test_deepest_unique_root_and_symlinks_are_consistent(tmp_path):
    parent=tmp_path/'work';nested=parent/'nested';nested.mkdir(parents=True)
    link=tmp_path/'alias';link.symlink_to(nested,target_is_directory=True)
    catalog(tmp_path,[('parent','Parent'),('nested','Nested')],[('parent',str(parent)),('nested',str(nested))])
    roots=saved_workspace_names(tmp_path)
    assert workspace_name(str(link/'src'),roots)=='Nested'
    assert workspace_name(str(parent/'other'),roots)=='Parent'
    assert workspace_name('relative/project',roots)==''


def test_migration_names_override_stale_legacy_labels_without_duplicate_ambiguity(tmp_path):
    work=tmp_path/'repo'
    catalog(tmp_path,[('native','Renamed project')],[('native',str(work))])
    state={'local-projects':{'old':{'name':'Old name','rootPaths':[str(work)]}},
           'app-server-project-id-by-legacy-project-id-by-host':{f'local:{tmp_path}':{'old':'native'}}}
    (tmp_path/'.codex-global-state.json').write_text(json.dumps(state))
    assert workspace_name(str(work),saved_workspace_names(tmp_path))=='Renamed project'


def test_corrupt_desktop_json_does_not_remove_native_workspace_context(tmp_path):
    catalog(tmp_path,[('native','Friendly')],[('native',str(tmp_path))])
    (tmp_path/'.codex-global-state.json').write_text('{partial')
    assert workspace_name(str(tmp_path),saved_workspace_names(tmp_path))=='Friendly'


def test_discovery_keeps_membership_separate_from_workspace_display(monkeypatch,tmp_path):
    work=tmp_path/'repo'
    catalog(tmp_path,[('p','Workspace name')],[('p',str(work))])
    monkeypatch.setattr(targets.sys,'platform','win32')
    monkeypatch.setattr(targets,'discover_homes',lambda:{tmp_path})
    monkeypatch.setattr(targets,'discover_windows',lambda:[])
    monkeypatch.setattr(targets,'_saved_threads',lambda _:[{'id':'one','title':'Chat','cwd':str(work)}])
    found=targets.discover_targets().targets[0]
    assert found.project_name==''
    assert found.workspace_name=='Workspace name'
    assert target_caption(found)=='Workspace name · Chat'


def test_deleted_migrated_project_is_not_revived_by_stale_legacy_metadata(tmp_path):
    work=tmp_path/'repo'
    catalog(tmp_path,[],[])
    state={'local-projects':{'old':{'name':'Deleted project','rootPaths':[str(work)]}},
           'app-server-project-id-by-legacy-project-id-by-host':{f'local:{tmp_path}':{'old':'deleted'}}}
    (tmp_path/'.codex-global-state.json').write_text(json.dumps(state))
    assert workspace_name(str(work),saved_workspace_names(tmp_path))==''
