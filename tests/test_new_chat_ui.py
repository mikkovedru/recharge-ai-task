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
from recharge_ai_task.model_options import ModelCatalog, ModelChoice, provider_model_spec
from recharge_ai_task.projects import Project, ProjectCatalog
project_ui.load_projects=lambda *args,**kwargs:ProjectCatalog(())
new_chat_ui.discover_models=lambda provider,**kwargs:ModelCatalog(
    provider,provider_model_spec(provider).fallback_models,'static')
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
    scroller=d.form.get_parent().get_parent()
    _,handle_y=editor.handle.translate_coordinates(d.form,0,0)
    scroller.get_vadjustment().set_value(max(0,handle_y-200));pump(w)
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


def test_model_and_effort_controls_for_all_six_providers():
    run_ui(r'''
import threading
w=make();stale_release=threading.Event();calls_seen=[]
try:
    def catalog_for(provider,profile=''):
        calls_seen.append((provider,profile))
        if provider=='codex':
            if profile!=str(profile_dir):
                stale_release.wait(timeout=2)
                return ModelCatalog('codex',(
                    ModelChoice('stale-model','Stale model',('low',),'low'),
                ),'live')
            return ModelCatalog('codex',(
                ModelChoice('gpt-6.3-astra','GPT-6.3 Astra (default)',('low','medium','high'),'medium'),
                ModelChoice('gpt-6.3-mini','GPT-6.3 Mini',('low','high','xhigh'),'low'),
            ),'live')
        if provider=='claude':
            return ModelCatalog('claude',provider_model_spec('claude').fallback_models,'static',
                note='Documented Claude Code aliases; enter any full model ID manually.')
        if provider=='muse':
            return ModelCatalog('muse',(),'unavailable',
                note='Muse model listing requires sign-in (muse login or META_API_KEY); enter a model ID manually.')
        if provider=='antigravity':
            return ModelCatalog('antigravity',(
                ModelChoice('gemini-helium-xhigh','Gemini Helium (XHigh)'),
            ),'live')
        if provider=='gemini':
            return ModelCatalog('gemini',provider_model_spec('gemini').fallback_models,'static')
        if provider=='opencode':
            return ModelCatalog('opencode',(
                ModelChoice('openai/gpt-5','openai/gpt-5'),
            ),'live')
        return ModelCatalog(provider,(),'unavailable')
    profile_dir=profile
    new_chat_ui.discover_models=catalog_for
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project))
    d.message.get_buffer().set_text('Test prompt')
    # Profile switch triggers reload and ignores stale Codex catalog result.
    d.profile.get_child().set_text(str(profile_dir));pump(w)
    stale_release.set();pump(w)
    model_rows=[row[0] for row in d.model.get_model()]
    assert model_rows[0]=='Provider default'
    assert 'GPT-6.3 Astra (default) — gpt-6.3-astra' in model_rows
    assert not any('stale-model' in text for text in model_rows)
    assert d.effort.get_visible() and not d.effort_entry.get_visible()
    d.model.set_active_id('gpt-6.3-astra');pump(w)
    assert d.request().model=='gpt-6.3-astra'
    effort_rows=[row[0] for row in d.effort.get_model()]
    assert effort_rows==['Provider default (medium)','low','medium','high']
    d.effort.set_active_id('medium');pump(w)
    assert d.request().effort=='medium'
    # Narrowing/switching models resets an effort absent from the new model's list.
    d.model.set_active_id('gpt-6.3-mini');pump(w)
    assert [row[0] for row in d.effort.get_model()]==['Provider default (low)','low','high','xhigh']
    assert d.request().effort==''
    d.effort.set_active_id('xhigh');pump(w)
    assert d.request().effort=='xhigh'
    # Raw typed model ID passes through verbatim.
    d.model.get_child().set_text('custom-codex-model');pump(w)
    assert d.request().model=='custom-codex-model'
    # Leading '-' fails validation and disables Add to targets.
    d.model.get_child().set_text('-bad');pump(w)
    assert not d.create.get_sensitive() and "'-'" in d.status.get_text()
    d.model.get_child().set_text('');pump(w)
    assert d.create.get_sensitive() and d.request().model==''

    # Claude: static aliases + effort dropdown.
    d.provider.set_active_id('claude');pump(w)
    claude_models=[row[0] for row in d.model.get_model()]
    assert claude_models[0]=='Provider default' and 'sonnet' in claude_models and 'opus' in claude_models
    assert d.effort.get_visible() and d.effort.get_sensitive()
    d.model.set_active_id('sonnet');d.effort.set_active_id('high');pump(w)
    assert d.request().model=='sonnet' and d.request().effort=='high'

    # Muse: effort dropdown + unavailable discovery note shown inline.
    d.provider.set_active_id('muse');pump(w)
    assert d.effort.get_visible() and d.effort.get_sensitive()
    assert 'muse login' in d.model_note.get_text()
    d.effort.set_active_id('ultra');pump(w)
    assert d.request().effort=='ultra'

    # Antigravity: display label maps back to canonical model ID.
    d.provider.set_active_id('antigravity');pump(w)
    agy_models=[row[0] for row in d.model.get_model()]
    assert 'Gemini Helium (XHigh) — gemini-helium-xhigh' in agy_models
    d.model.set_active_id('gemini-helium-xhigh');d.effort.set_active_id('high');pump(w)
    assert d.request().model=='gemini-helium-xhigh' and d.request().effort=='high'

    # Gemini: effort dropdown disabled with clear explanation.
    d.provider.set_active_id('gemini');pump(w)
    assert d.effort.get_visible() and not d.effort.get_sensitive()
    assert 'Not supported by Gemini CLI' in [row[0] for row in d.effort.get_model()][0]
    assert 'modelConfigs.customAliases' in d.effort.get_tooltip_text()
    assert d.request().effort==''
    d.model.set_active_id('pro');pump(w)
    assert d.request().model=='pro'

    # OpenCode: editable variant disabled when model empty, enabled with provider/model, validates format.
    d.provider.set_active_id('opencode');pump(w)
    assert not d.effort.get_visible() and d.effort_entry.get_visible()
    assert not d.effort_entry.get_sensitive()
    d.model.get_child().set_text('missing-slash');pump(w)
    assert d.effort_entry.get_sensitive()
    assert not d.create.get_sensitive() and 'provider/model' in d.status.get_text()
    d.model.get_child().set_text('openai/gpt-5');pump(w)
    assert d.create.get_sensitive() and d.request().model=='openai/gpt-5'
    d.effort_entry.get_child().set_text('high');pump(w)
    assert d.create.get_sensitive() and d.request().effort=='high'
    # Clearing model while variant is set keeps entry editable so user can fix it and reports error.
    d.model.get_child().set_text('');pump(w)
    assert d.effort_entry.get_sensitive()
    assert not d.create.get_sensitive() and 'requires a provider/model' in d.status.get_text()
    d.effort_entry.get_child().set_text('');pump(w)
    assert not d.effort_entry.get_sensitive() and d.create.get_sensitive()
    # Explicit refresh calls discover_models again.
    before_calls=len(calls_seen)
    d.model_refresh.clicked();pump(w)
    assert len(calls_seen)>before_calls
finally:stale_release.set();w.destroy()
''')


def test_model_effort_state_retention_and_queue_persistence():
    run_ui(r'''
from recharge_ai_task import queued_chats
w=make()
try:
    new_chat_ui.discover_models=lambda provider,profile='':ModelCatalog(
        provider,
        (ModelChoice('gpt-6.3-astra','GPT-6.3 Astra',('low','medium','high'),'medium'),)
        if provider=='codex' else provider_model_spec(provider).fallback_models,
        'live' if provider=='codex' else 'static')
    new_chat_ui.queue_chat=queued_chats.queue_chat
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile))
    d.message.get_buffer().set_text('Persist model and effort');pump(w)
    d.model.set_active_id('gpt-6.3-astra');d.effort.set_active_id('high');pump(w)
    assert d.request().model=='gpt-6.3-astra' and d.request().effort=='high'
    # Switching away does not leak Codex selection into Claude.
    d.provider.set_active_id('claude');pump(w)
    assert d.request().model=='' and d.request().effort==''
    d.model.set_active_id('opus');d.effort.set_active_id('low');pump(w)
    # Switching back restores Codex selection verbatim.
    d.provider.set_active_id('codex');pump(w)
    assert d.request().model=='gpt-6.3-astra' and d.request().effort=='high'
    assert d.model.get_child().get_text()=='GPT-6.3 Astra — gpt-6.3-astra'
    # Claude state is retained too.
    d.provider.set_active_id('claude');pump(w)
    assert d.request().model=='opus' and d.request().effort=='low'
    # Switch back to Codex and queue for real.
    d.provider.set_active_id('codex');pump(w)
    d.response(Gtk.ResponseType.OK);pump(w)
    assert d.finished and d.target is not None
    assert d.target.new_chat['model']=='gpt-6.3-astra'
    assert d.target.new_chat['effort']=='high'
    saved=next(t for t in AppConfig.load().targets() if t.key==d.target.key)
    assert saved.new_chat['model']=='gpt-6.3-astra'
    assert saved.new_chat['effort']=='high'
    assert queued_chats.snapshot(d.target.key)['phase']=='queued'
finally:w.destroy()
''')


def test_dialog_action_arrow_navigation_does_not_hijack_entries():
    run_ui(r'''
w=make()
try:
    w.new_chat_button.clicked();d=w.new_chat_dialog;pump(w)
    d.folder.get_child().set_text(str(project));d.profile.get_child().set_text(str(profile))
    d.message.get_buffer().set_text('Arrow test');pump(w)
    d.resize(440,380);pump(w)
    assert d.get_size().width<=440 and d.get_size().height<=380
    assert d.create.get_visible() and d.create.get_allocation().height>0
    assert d.form.get_parent().get_parent().get_vadjustment().get_upper()>0
    xid=str(d.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True,timeout=5)
    # Right/Left switch focus between Cancel and Add to targets.
    d.cancel.grab_focus();pump(w)
    subprocess.run(['xdotool','key','Right'],check=True);pump(w)
    assert d.create.has_focus()
    subprocess.run(['xdotool','key','Left'],check=True);pump(w)
    assert d.cancel.has_focus()
    # Left/Right inside the model entry move cursor instead of jumping to action buttons.
    entry=d.model.get_child()
    entry.set_text('abc');entry.grab_focus();entry.set_position(3);pump(w)
    subprocess.run(['xdotool','key','Left'],check=True);pump(w)
    assert entry.has_focus() and entry.get_position()==2
    subprocess.run(['xdotool','key','Right'],check=True);pump(w)
    assert entry.has_focus() and entry.get_position()==3
finally:w.destroy()
''')
