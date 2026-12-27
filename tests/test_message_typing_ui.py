"""Native checks for responsive message editing and persistence."""
import os
import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')


def test_custom_typing_updates_preview_and_saves_before_selection_and_close():
    run_gui(r'''
from recharge_ai_task import followup_queue
followup_queue.add_followup(a,text='Queued message')
w=make();p=w.recipient_panel
try:
    p.select_recipient(a.key);pump(w)
    old_rows=list(p.followup_list.get_children())
    p.message_buffer.set_text('Draft alpha')
    assert w.selected[a.key].custom_prompt=='Draft alpha'
    assert 'Draft alpha' in p.rows[a.key].followup_items_label.get_text()
    original=next(r for r in p.followup_list.get_children() if getattr(r,'item_id',None)=='original_message')
    assert original.message_label.get_text()=='Draft alpha'
    assert old_rows==list(p.followup_list.get_children())
    p.list.unselect_all();p.list.select_row(p.rows[b.key])
    assert p.selected_key==b.key
    assert next(t for t in AppConfig.load().chosen_targets() if t.key==a.key).custom_prompt=='Draft alpha'
    p.custom.set_active(True);p.message_buffer.set_text('Draft beta')
    w.destroy()
    saved={t.key:t for t in AppConfig.load().chosen_targets()}
    assert saved[a.key].custom_prompt=='Draft alpha' and saved[b.key].custom_prompt=='Draft beta'
finally:
    if not w.closed:w.destroy()
''')


def test_default_typing_updates_inherited_preview_and_send_uses_latest():
    run_gui(r'''
from recharge_ai_task import target_ui,manual_goal_continuation as manual
from recharge_ai_task.target_delivery import DeliveryResult
w=make();p=w.recipient_panel;sent=[]
try:
    p.select_recipient(b.key);pump(w)
    w.signal_buffer.set_text('Latest default')
    assert w._prompt_text()=='Latest default'
    assert p.message_buffer.get_text(*p.message_buffer.get_bounds(),True)=='Latest default'
    assert AppConfig.load().continue_prompt=='Latest default'
    manual.capture_goals=lambda targets:{}
    target_ui.send_signals=lambda targets,text,**kw: sent.append(text) or [DeliveryResult(t,True,'accepted') for t in targets]
    w.send();pump(w)
    assert sent==['Latest default']
    assert not w._message_edit_timer
finally:w.destroy()
''')


def test_message_edits_coalesce_refresh_and_tray_reload():
    run_gui(r'''
w=make();p=w.recipient_panel;calls=[]
try:
    p.select_recipient(a.key);pump(w)
    w._reload_saved_settings=lambda:calls.append('reload')
    for char in 'abc':
        p.message_buffer.insert(p.message_buffer.get_end_iter(),char)
        while Gtk.events_pending():Gtk.main_iteration_do(False)
    assert w._message_edit_timer and not calls
    pump(w,.5)
    assert not w._message_edit_timer and calls==['reload']
    assert next(t for t in AppConfig.load().chosen_targets() if t.key==a.key).custom_prompt.endswith('abc')
finally:w.destroy()
''')
