"""Unit and Xvfb GTK GUI tests for global execution history view and ActivityLog.query()."""
from __future__ import annotations

import os

import pytest

from recharge_ai_task.activity import ActivityLog
from recharge_ai_task.history_ui import (
    HistoryFilter,
    HistoryRow,
    distinct_filter_options,
    filter_history_entries,
    history_status_display,
    history_summary_text,
)
from recharge_ai_task.targets import Target


def _target(provider: str, title: str, project: str) -> Target:
    return Target(
        kind="session",
        id=f"{provider}-{title}",
        title=title,
        instance="/tmp",
        provider=provider,
        project_name=project,
    )


def test_activity_log_query_filters_parameterized():
    log = ActivityLog()
    log.record(_target("codex", "Alpha 100%_fix", "RepoA"), "automatic", "prompt", "accepted", "ok", "Go")
    log.record(_target("claude", "Beta Review", "RepoB"), "manual", "followup_prompt", "failed", "err", "Wait")
    log.record(_target("codex", "Gamma Task", "RepoA"), "automatic", "goal", "skipped", "paused", "")

    assert len(log.query()) == 3
    assert [r["title"] for r in log.query(provider="codex")] == ["Gamma Task", "Alpha 100%_fix"]
    assert [r["title"] for r in log.query(project_name="RepoB")] == ["Beta Review"]
    assert [r["title"] for r in log.query(action="goal")] == ["Gamma Task"]
    assert [r["title"] for r in log.query(status="failed")] == ["Beta Review"]
    # Literal LIKE wildcard characters must not match unrelated rows.
    assert [r["title"] for r in log.query(session="100%_fix")] == ["Alpha 100%_fix"]
    assert [r["title"] for r in log.query(session="beta")] == ["Beta Review"]
    assert log.query(provider="claude", project_name="RepoA") == []


def test_history_pure_helpers_and_summary():
    entries = [
        {"id": 1, "created": 100.0, "provider": "codex", "project_name": "ProjA", "title": "Alpha Chat", "source": "automatic", "action": "prompt", "status": "accepted", "detail": "Sent", "message": "Hello"},
        {"id": 2, "created": 200.0, "provider": "claude", "project_name": "ProjB", "title": "Beta Chat", "source": "manual", "action": "followup_prompt", "status": "failed", "detail": "Rejected", "message": "Retry"},
    ]
    opts = distinct_filter_options(entries)
    assert opts == {
        "providers": ["claude", "codex"],
        "projects": ["ProjA", "ProjB"],
        "actions": ["followup_prompt", "prompt"],
        "statuses": ["accepted", "failed"],
    }
    all_rows = filter_history_entries(entries, HistoryFilter())
    assert [r.event_id for r in all_rows] == [2, 1]
    assert all(isinstance(r, HistoryRow) for r in all_rows)
    assert history_status_display("accepted") == ("Accepted", "success")
    assert history_status_display("failed") == ("Failed", "error")
    assert history_status_display("skipped") == ("Skipped", "warning")
    assert history_summary_text(all_rows, 2) == "2 execution events"
    assert history_summary_text([], 0) == "No execution history recorded"

    filtered = filter_history_entries(entries, HistoryFilter(provider="codex", session_query="alpha"))
    assert [r.event_id for r in filtered] == [1]
    assert history_summary_text(filtered, 2) == "Showing 1 of 2 execution events"


def test_history_search_matches_full_detail_and_message_with_other_filters():
    entries = [
        {"id": 1, "provider": "codex", "action": "prompt", "title": "Alpha", "detail": "Unicode Straße", "message": "x" * 170 + " Hidden Needle"},
        {"id": 2, "provider": "claude", "action": "prompt", "title": "Other", "detail": "STRASSE", "message": "Hidden Needle"},
        {"id": 3, "provider": "codex", "action": "goal", "title": "Third", "detail": "strasse", "message": "Hidden Needle"},
    ]
    def ids(query):
        return [row.event_id for row in filter_history_entries(entries, HistoryFilter(provider="CODEX", action="PROMPT", session_query=query))]

    assert ids(" alpha ") == [1]
    assert ids("STRASSE") == [1]
    assert ids("hidden needle") == [1]
    assert ids("missing") == []
    row = filter_history_entries(entries, HistoryFilter(session_query="hidden needle"))[-1]
    assert "Hidden Needle" not in row.message_preview


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_history_button_dialog_filters_clear_and_escape():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
from recharge_ai_task.activity import ActivityLog
from recharge_ai_task.history_ui import GlobalHistoryDialog

log = ActivityLog()
log.record(Target("thread", "c1", "Codex Alpha", instance="/tmp", provider="codex", project_name="ProjA"), "automatic", "prompt", "accepted", "ok", "msg1")
log.record(Target("session", "l1", "Claude Beta", instance="/tmp", provider="claude", project_name="ProjB"), "manual", "followup_prompt", "failed", "boom", "msg2")
log.record(Target("thread", "c2", "Codex Gamma", instance="/tmp", provider="codex", project_name="ProjB"), "automatic", "goal", "skipped", "paused", "msg3")

w = make()
try:
    assert "Ctrl+Shift+H" in (w.history_button.get_tooltip_text() or "")
    w.history_button.clicked()
    w.flush_storage_worker(timeout=2.0)
    pump(w)
    dlg = w.history_dialog
    assert isinstance(dlg, GlobalHistoryDialog) and not dlg.closed
    view = dlg.history_view
    assert w.open_history() is dlg
    assert len(view.rows) == 3

    view.provider_filter.set_active_id("codex"); pump(w)
    assert len(view.rows) == 2 and all(r.provider == "codex" for r in view.rows)

    view.project_filter.set_active_id("ProjB"); pump(w)
    assert [r.session_title for r in view.rows] == ["Codex Gamma"]

    view.action_filter.set_active_id("prompt"); pump(w)
    assert len(view.rows) == 0
    assert view.empty_label.get_visible()

    view.clear_button.clicked(); pump(w)
    assert len(view.rows) == 3

    view.session_search.set_text("beta"); pump(w)
    assert [r.session_title for r in view.rows] == ["Claude Beta"]

    esc = Gdk.EventKey()
    esc.type = Gdk.EventType.KEY_PRESS
    esc.keyval = Gdk.KEY_Escape
    esc.state = 0
    assert dlg._on_key_press(dlg, esc) is True
    assert dlg.closed is True
finally:
    w.destroy()
''')


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_history_search_matches_full_message():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
from recharge_ai_task.activity import ActivityLog
log = ActivityLog()
log.record(a, "manual", "prompt", "accepted", "Unique detail", "x" * 170 + " Hidden Needle")
w = make()
try:
    w.history_button.clicked(); w.flush_storage_worker(timeout=2); pump(w)
    view = w.history_dialog.history_view
    view.session_search.set_text("unique detail"); pump(w)
    assert len(view.rows) == 1
    view.session_search.set_text("hidden needle"); pump(w)
    assert len(view.rows) == 1
    assert "Hidden Needle" not in view.rows[0].message_preview
    view.session_search.set_text("absent"); pump(w)
    assert not view.rows
finally:
    w.destroy()
''')


def test_history_copy_preserves_detail_only_and_all_stored_fields():
    import json
    from recharge_ai_task.history_ui import format_history_copy
    entries=[{'id':2,'created':20.5,'provider':'codex','source':'manual','title':'β','detail':'Second\nline','message':'long '*100},
             {'id':1,'created':10.0,'provider':'claude','detail':'First detail','message':'Other'}]
    assert format_history_copy(entries,details_only=True)=='Second\nline\n\nFirst detail'
    assert json.loads(format_history_copy(entries))==entries
    assert len(json.loads(format_history_copy(entries))[0]['message'])>160


@pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS')!='1',reason='Requires isolated GTK/X11')
def test_history_selected_rows_copy_from_pointer_menu_buttons_and_keyboard():
    from test_monitoring_status_ui import run_gui
    run_gui(r'''
import json
from recharge_ai_task.activity import ActivityLog
log=ActivityLog()
for index in range(3):
    log.record(a,'manual','prompt','accepted',f'Detail {index}\nContinuation',f'Message {index} '+('long '*80))
w=make()
try:
    w.history_button.clicked();w.flush_storage_worker(timeout=2);pump(w)
    dialog=w.history_dialog;view=dialog.history_view
    selection=view.tree.get_selection();selection.unselect_all()
    assert not view.copy_details_button.get_sensitive() and not view.copy_all_button.get_sensitive()
    selection.select_path('0');selection.select_path('1');pump(dialog)
    expected='\n\n'.join(row.detail for row in view.rows[:2])
    def right_click(index):
        dialog.present();pump(dialog)
        origin=view.tree.get_bin_window().get_origin();x,y=origin[-2:]
        rect=view.tree.get_cell_area(Gtk.TreePath.new_from_string(str(index)),view.tree.get_columns()[0])
        subprocess.run(['xdotool','mousemove',str(x+rect.x+10),str(y+rect.y+rect.height//2),'click','3'],check=True)
        pump(dialog)
    right_click(0)
    assert view.copy_menu.get_visible() and selection.count_selected_rows()==2
    view.copy_details_menu_item.activate();view.copy_menu.popdown();pump(dialog)
    clipboard=Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    assert clipboard.wait_for_text()==expected
    click(view.copy_all_button,dialog)
    copied=json.loads(clipboard.wait_for_text())
    assert [entry['id'] for entry in copied]==[row.event_id for row in view.rows[:2]]
    assert all(len(entry['message'])>160 for entry in copied)
    assert {'created','provider','project_name','source','action','status','detail','message','title','id'}<=set(copied[0])
    right_click(2)
    assert selection.count_selected_rows()==1
    view.copy_all_menu_item.activate();view.copy_menu.popdown();pump(dialog)
    assert json.loads(clipboard.wait_for_text())[0]['id']==view.rows[2].event_id
    view.tree.grab_focus();selection.unselect_all();selection.select_path('0');selection.select_path('2');pump(dialog)
    view._rebuild_rows();pump(dialog)
    assert selection.count_selected_rows()==2
    xid=str(dialog.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True,timeout=5)
    subprocess.run(['xdotool','key','ctrl+shift+c'],check=True,timeout=5);pump(dialog)
    assert clipboard.wait_for_text()=='\n\n'.join(view.rows[index].detail for index in (0,2))
    click(view.copy_details_button,dialog)
    assert clipboard.wait_for_text()=='\n\n'.join(view.rows[index].detail for index in (0,2))
    selection.unselect_all();pump(dialog)
    assert not view.copy_details_button.get_sensitive() and not view.copy_all_menu_item.get_sensitive()
    assert not view.copy_selected()
finally:w.destroy()
''')


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_history_loads_latest_3000_and_preserves_selection():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
from contextlib import closing
from recharge_ai_task.activity import ActivityLog
from recharge_ai_task.history_ui import GlobalHistoryView
log = ActivityLog()
with closing(log._connect()) as db, db:
    db.executemany("INSERT INTO activity(created,title,source,action,status,detail,message,project_name,provider) VALUES (?,?,?,?,?,?,?,?,?)",
                   [(float(i), f"Chat {i}", "manual", "prompt", "accepted", "", "", "", "codex") for i in range(3001)])
view = GlobalHistoryView()
try:
    view.refresh(use_worker=False)
    assert len(view.rows) == 3000
    assert view.rows[0].session_title == "Chat 3000"
    assert view.rows[-1].session_title == "Chat 1"
    selected_id = view.rows[-1].event_id
    view.tree.get_selection().select_path(Gtk.TreePath.new_from_indices([2999]))
    view.refresh(use_worker=False)
    model, selected = view.tree.get_selection().get_selected_rows()
    assert len(selected) == 1 and int(model[selected[0]][9]) == selected_id
    assert len(log.query(limit=5000)) == 3001
finally:
    view.destroy()
''')
