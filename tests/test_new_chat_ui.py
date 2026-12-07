"""Exercise the composer with offline launches, real GTK keyboard/pointer events and resizing."""
import os
import subprocess
import sys

import pytest
from test_monitoring_status_ui import BOOT

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK display')


def run_ui(body):
    result = subprocess.run([sys.executable, '-c', BOOT + r'''
from recharge_ai_task import new_chat_ui, project_ui
from recharge_ai_task.projects import Project, ProjectCatalog
project_ui.load_projects=lambda *args,**kwargs:ProjectCatalog(())
from recharge_ai_task.new_chat import NewChatResult,NewChatError
project=config_dir()/'arbitrary project';project.mkdir()
profile=config_dir()/'profile';profile.mkdir()
calls=[]
def launch(request):
    calls.append(request)
    return NewChatResult('Launched fixture terminal; acceptance is not confirmed.')
new_chat_ui.queue_chat=launch
''' + body], capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'CRITICAL' not in result.stderr, result.stderr
    assert 'Traceback' not in result.stderr, result.stderr


def test_modes_provider_switches_validation_and_no_monitoring_side_effects():
    run_ui(r'''
w=make()
try:
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    assert d.get_transient_for() is w and d.get_modal()
    assert not d.create.get_sensitive()
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile))
    d.message.get_buffer().set_text('Initial message\nwith Unicode: Привет');pump(w)
    assert d.create.get_sensitive()
    d.mode.set_active_id('both')
    assert not d.create.get_sensitive()
    d.goal.get_buffer().set_text('Native objective')
    assert d.create.get_sensitive() and d.request().goal=='Native objective'
    for provider in ('claude','muse','gemini','opencode'):
        d.provider.set_active_id(provider);pump(w)
        assert d.mode.get_active_id()=='message'
        assert len(d.mode.get_model())==1
        assert not d.goal_box.get_visible() and not d.profile_box.get_visible()
        assert d.request().goal=='' and d.create.get_sensitive()
    d.provider.set_active_id('antigravity');pump(w)
    assert len(d.mode.get_model())==3
    assert not d.profile_box.get_visible()
    d.mode.set_active_id('goal');pump(w)
    assert not d.message_box.get_visible() and d.goal_box.get_visible()
    assert d.request().goal=='Native objective' and d.create.get_sensitive()
    d.mode.set_active_id('both');pump(w)
    assert d.message_box.get_visible() and d.goal_box.get_visible()
    assert d.request().message.startswith('Initial message') and d.request().goal=='Native objective'
    d.provider.set_active_id('codex');d.mode.set_active_id('goal');pump(w)
    assert not d.message_box.get_visible() and d.request().message==''
    assert d.goal_box.get_visible() and d.request().goal=='Native objective'
    d.mode.set_active_id('both');pump(w)
    assert d.message_box.get_visible()
    d.resize(440,360);pump(w)
    assert d.get_size().width<=440 and d.get_size().height<=360,d.get_size()
    assert d.create.get_visible() and d.create.get_allocation().height>0
    # Scrolling contains both editors; shrinking never pushes action buttons out.
    assert d.form.get_parent().get_parent().get_vadjustment().get_upper()>0
    before=AppConfig.load().desktop_targets
    d.response(Gtk.ResponseType.OK);pump(w)
    assert len(calls)==1 and calls[0].cwd==str(project) and calls[0].provider=='codex'
    assert calls[0].message.startswith('Initial message') and calls[0].goal=='Native objective'
    assert d.finished and not d.create.get_sensitive() and d.cancel.get_label()=='Close'
    assert AppConfig.load().desktop_targets==before
    d.response(Gtk.ResponseType.OK);pump(w)
    assert len(calls)==1
finally:w.destroy()
''')


def test_partial_creation_blocks_duplicate_but_keeps_exact_chat_link():
    run_ui(r'''
w=make()
try:
    def uncertain(request):
        calls.append(request)
        raise NewChatError('Created chat; activation unconfirmed.',target=replace(a,deeplink='codex://threads/'+a.id),attempted=True)
    new_chat_ui.queue_chat=uncertain
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile))
    d.message.get_buffer().set_text('Hello');pump(w)
    d.response(Gtk.ResponseType.OK);pump(w)
    assert d.finished and d.target.id==a.id and d.open.get_visible()
    assert 'unconfirmed' in d.status.get_text() and not d.create.get_sensitive()
    assert d.get_default_widget() is d.cancel
    assert len(calls)==1
    d.response(Gtk.ResponseType.OK);pump(w);assert len(calls)==1
finally:w.destroy()
''')


def test_keyboard_mouse_and_editor_corner_drag():
    run_ui(r'''
w=make()
try:
    # Pointer action opens the composer from the visible list toolbar.
    click(w.new_chat_button,w);d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile))
    d.message.get_buffer().set_text('Keyboard message')
    d.resize(640,680);pump(w)
    xid=str(d.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True,timeout=5)
    editor=d.message_box.get_children()[1]
    x,y=editor.handle.translate_coordinates(d,9,9)
    before=editor.editor_size()[1]
    subprocess.run(['xdotool','mousemove','--window',xid,str(x),str(y),'mousedown','1'],check=True)
    pump(w)
    subprocess.run(['xdotool','mousemove','--window',xid,str(x),str(y+45)],check=True);pump(w)
    subprocess.run(['xdotool','mouseup','1'],check=True);pump(w)
    assert editor.editor_size()[1]>=before+30,(before,editor.editor_size())
    d.cancel.grab_focus();pump(w)
    subprocess.run(['xdotool','key','Right'],check=True);pump(w)
    assert d.create.has_focus()
    # Enter in the multiline editor inserts text; Ctrl+Enter starts once.
    d.message.grab_focus();pump(w)
    subprocess.run(['xdotool','key','End','Return'],check=True);pump(w)
    assert not calls and '\n' in d._text(d.message)
    subprocess.run(['xdotool','key','ctrl+Return'],check=True);pump(w)
    assert len(calls)==1 and d.finished
finally:w.destroy()
''')


def test_pending_launch_blocks_duplicate_and_safe_errors_allow_retry():
    run_ui(r'''
import threading
w=make();release=threading.Event()
try:
    def delayed(request):
        calls.append(request)
        release.wait(timeout=3)
        raise FileNotFoundError('Install the chosen provider')
    new_chat_ui.queue_chat=delayed
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile))
    d.message.get_buffer().set_text('Hello');pump(w)
    d.response(Gtk.ResponseType.OK);pump(w)
    assert d.busy and not d.cancel.get_sensitive() and not d.create.get_sensitive()
    d.response(Gtk.ResponseType.OK);d.response(Gtk.ResponseType.CANCEL);pump(w)
    assert not d.closed and len(calls)==1
    release.set();pump(w)
    assert not d.finished and not d.busy and d.create.get_sensitive()
    assert 'Install the chosen provider' in d.status.get_text()
    new_chat_ui.queue_chat=launch
    d.response(Gtk.ResponseType.OK);pump(w)
    assert d.finished and len(calls)==2
finally:release.set();w.destroy()
''')


def test_choose_named_project_and_create_new_project_with_new_folder():
    run_ui(r'''
w=make()
try:
    project_ui.load_projects=lambda provider,profile,**kw:ProjectCatalog((
        Project('p1','Friendly project',(str(project),),profile=profile),
        Project('p2','Another project with the same folder',(str(project),),profile=profile)))
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.profile.get_child().set_text(str(profile));pump(w)
    assert len(d.project.get_model())==3
    assert 'Friendly project' in [row[0] for row in d.project.get_model()][1]
    d.project.set_active_id('p2');pump(w)
    assert d.folder.get_child().get_text()==str(project)
    assert d.request().project_id=='p2'
    # Creating a project is independent of starting a chat; it works with no prompt.
    project_ui.create_project=lambda req: (Path(req.cwd).mkdir() or
        Project('new-id',req.name,(req.cwd,),profile=req.profile))
    click(d.projects.new_button,d);p=d.projects.dialog;pump(w)
    p.name.set_text('');pump(w)
    assert not p.create.get_sensitive(),(p.name.get_text(),p.status.get_text())
    p.name.set_text('A brand new project')
    newfolder=config_dir()/'new workspace'
    p.folder.set_text(str(newfolder))
    assert not p.create.get_sensitive()
    p.make_folder.set_active(True);pump(w)
    assert p.create.get_sensitive()
    click(p.create,p);pump(w)
    assert p.closed and newfolder.is_dir() and not calls
    assert d.project.get_active_id()=='new-id'
    assert d.folder.get_child().get_text()==str(newfolder)
    d.message.get_buffer().set_text('Start here')
    assert d.create.get_sensitive()
    d.response(Gtk.ResponseType.OK);pump(w)
    assert len(calls)==1 and calls[0].project_id=='new-id' and calls[0].cwd==str(newfolder)
finally:w.destroy()
''')


def test_provider_and_profile_changes_discard_stale_project_results():
    run_ui(r'''
import threading
w=make();release=threading.Event()
try:
    def delayed(provider,home,**kw):
        if home!=str(profile):
            release.wait(timeout=2)
            return ProjectCatalog((Project('stale','Wrong profile',(str(project),),profile=home),))
        return ProjectCatalog((Project('correct','Correct profile',(str(project),),profile=home),))
    project_ui.load_projects=delayed
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.profile.get_child().set_text(str(profile));pump(w)
    release.set();pump(w)
    assert set(d.projects.records)=={'correct'}
    d.project.set_active_id('correct');assert d.request().project_id=='correct'
    d.provider.set_active_id('claude');pump(w)
    assert d.request().project_id==''
finally:release.set();w.destroy()
''')


def test_refresh_preserves_projectless_choice_and_blocks_removed_project():
    run_ui(r'''
w=make()
try:
    data=[Project('p','Named project',(str(project),),profile=str(profile))]
    project_ui.load_projects=lambda *args,**kw:ProjectCatalog(tuple(data))
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile));pump(w)
    assert d.project.get_active_id()==''
    d.projects.refresh();pump(w);assert d.project.get_active_id()==''
    d.project.set_active_id('p');d.message.get_buffer().set_text('Hello');pump(w)
    assert d.request().project_id=='p' and d.create.get_sensitive()
    d.folder.get_child().set_text(str(profile));d.projects.refresh();pump(w)
    assert d.folder.get_child().get_text()==str(profile)
    data.clear();d.projects.refresh();pump(w)
    assert d.project.get_active_id()=='p' and d.projects.missing_selection=='p'
    assert not d.create.get_sensitive()
    d.project.set_active_id('');pump(w)
    assert not d.projects.missing_selection and d.create.get_sensitive()
    # Retry uses the same operation key; a changed payload represents a new request.
    d.projects.new_button.clicked();p=d.projects.dialog;pump(w)
    p.name.set_text('A project');p.folder.set_text(str(project))
    first=p.request();assert p.request().operation_id==first.operation_id
    p.name.set_text('A different project')
    assert p.request().operation_id!=first.operation_id
    p.destroy()
finally:w.destroy()
''')


def test_real_queue_adds_visible_selected_target_without_creating_or_sending():
    run_ui(r'''
from recharge_ai_task import queued_chats,new_chat
w=make()
try:
    for key in list(w.selected):w.remove_recipient(key)
    new_chat_ui.queue_chat=queued_chats.queue_chat
    new_chat.start_chat=lambda *args,**kw: (_ for _ in ()).throw(AssertionError('Provider touched while queuing'))
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile))
    d.message.get_buffer().set_text('Initial queued message');pump(w)
    d.mode.set_active_id('both');d.goal.get_buffer().set_text('Initial queued goal');pump(w)
    assert 'Nothing is created or sent now' in d.status.get_text()
    d.response(Gtk.ResponseType.OK);pump(w)
    assert d.finished and d.target is not None
    key=d.target.key
    assert key in w.selected and key in w.recipient_panel.rows
    assert any(row[17]==key and row[10]=='Queued' for row in w.store)
    config=AppConfig.load()
    assert not config.monitoring_enabled and key in config.recipient_keys
    assert queued_chats.snapshot(key)['phase']=='queued'
    assert not any(command.startswith('start-watch') for command in commands)
    d.cancel.clicked();pump(w)
    # Manual Send now cannot bypass monitoring/quota for pending new chats.
    w.send_button.clicked();pump(w)
    assert queued_chats.snapshot(key)['phase']=='queued'
    w.refresh();pump(w)
    assert key in w.selected and key in w.recipient_panel.rows
    recreated=make();pump(recreated)
    assert key in recreated.selected and recreated.selected[key].task_status=='Queued'
    recreated.destroy()
    native=Target('thread','created-id','Created chat',instance=str(profile),cwd=str(project),deeplink='codex://threads/created-id')
    queued_chats._update(key,phase='started',actual=native,completed=('prompt','goal'))
    w._apply_inventory(Inventory([native]));pump(w)
    assert w.selected[key].id=='created-id' and w.selected[key].key==key
    assert len([row for row in w.store if row[4]=='created-id'])==1
    w.remove_recipient(key);w._apply_inventory(Inventory([native]));pump(w)
    row=next(row for row in w.store if row[4]=='created-id')
    assert row[17]==key and not row[18]  # Removing/re-adding retains allowances.
finally:w.destroy()
''')
