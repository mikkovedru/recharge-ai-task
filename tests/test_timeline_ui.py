"""Unit and Xvfb GTK GUI tests for the upcoming operations timeline."""
from __future__ import annotations

import os

import pytest

from recharge_ai_task.scheduler.lifecycle import (
    ScheduledTask,
    TaskLifecycleState,
    TaskOperationKind,
)
from recharge_ai_task.timeline_ui import (
    TimelineRow,
    build_timeline_rows,
    format_timeline_when,
    lifecycle_state_display,
    operation_display_label,
    timeline_summary_text,
)


def _task(
    task_id: str,
    *,
    provider: str = "codex",
    op: TaskOperationKind = TaskOperationKind.SEND_MESSAGE,
    state: TaskLifecycleState = TaskLifecycleState.READY,
    title: str = "Demo chat",
    scheduled_at: float | None = None,
    conditions: tuple[str, ...] = ("Ready",),
    source: str = "recovery",
) -> ScheduledTask:
    return ScheduledTask(
        task_id=task_id,
        operation=op,
        state=state,
        provider=provider,
        profile="/tmp",
        session_key=f"{provider}:{task_id}",
        title=title,
        scheduled_at=scheduled_at,
        conditions=conditions,
        source=source,
    )


def test_format_when_operation_and_state_displays():
    now = 1_700_000_000.0
    assert format_timeline_when(None, TaskLifecycleState.READY, now=now) == ("Now (ready)", now)
    assert format_timeline_when(None, TaskLifecycleState.WAITING_FOR_CONDITIONS, now=now)[0] == "Waiting for condition"
    assert format_timeline_when(now - 5, TaskLifecycleState.READY, now=now)[0] == "Now (ready)"
    assert format_timeline_when(now - 5, TaskLifecycleState.WAITING_FOR_CONDITIONS, now=now)[0] == "Due now"
    text_5m, ts_5m = format_timeline_when(now + 300, TaskLifecycleState.WAITING_FOR_CONDITIONS, now=now)
    assert text_5m.startswith("In 5m (") and ts_5m == now + 300
    assert format_timeline_when(now + 7200, TaskLifecycleState.WAITING_FOR_CONDITIONS, now=now)[0].startswith("In 2h (")
    assert format_timeline_when(now + 172800, TaskLifecycleState.WAITING_FOR_CONDITIONS, now=now)[0].startswith("In 2d (")

    assert operation_display_label(TaskOperationKind.SEND_MESSAGE) == "Send message"
    assert operation_display_label(TaskOperationKind.RESUME_GOAL) == "Resume goal"
    assert operation_display_label(TaskOperationKind.CREATE_CHAT) == "Create chat"
    assert operation_display_label(TaskOperationKind.PUSH_NATIVE_QUEUE) == "Push native queue"

    assert lifecycle_state_display(TaskLifecycleState.READY) == ("Ready", "success")
    assert lifecycle_state_display(TaskLifecycleState.WAITING_FOR_CONDITIONS) == ("Waiting", "warning")
    assert lifecycle_state_display(TaskLifecycleState.UNCERTAIN) == ("Uncertain", "error")
    assert lifecycle_state_display(TaskLifecycleState.DISPATCHED) == ("Dispatched", "info")
    assert lifecycle_state_display(TaskLifecycleState.QUEUED) == ("Queued", "muted")


def test_build_timeline_rows_sorting_filtering_and_summary():
    now = 1_700_000_000.0
    tasks = [
        _task("t-wait", provider="claude", state=TaskLifecycleState.WAITING_FOR_CONDITIONS, scheduled_at=None, conditions=("Provider paused",)),
        _task("t-later", provider="codex", op=TaskOperationKind.PUSH_NATIVE_QUEUE, state=TaskLifecycleState.WAITING_FOR_CONDITIONS, scheduled_at=now + 600, conditions=("Waiting for quota reset", "Retry backoff")),
        _task("t-now", provider="codex", state=TaskLifecycleState.READY, scheduled_at=now, title="Ready chat"),
    ]
    rows = build_timeline_rows(tasks, now=now)
    assert [r.task_id for r in rows] == ["t-now", "t-later", "t-wait"]
    assert all(isinstance(r, TimelineRow) for r in rows)
    assert "Waiting for quota reset · Retry backoff" == rows[1].conditions_text
    assert "Provider paused" in rows[2].tooltip_text
    assert timeline_summary_text(rows) == "3 upcoming operations: 1 ready, 2 waiting"
    assert timeline_summary_text([]) == "No upcoming operations scheduled"

    claude_only = build_timeline_rows(tasks, provider_filter="claude", now=now)
    assert [r.task_id for r in claude_only] == ["t-wait"]
    assert timeline_summary_text(claude_only) == "1 upcoming operation: 1 waiting"


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_timeline_button_dialog_filter_refresh_and_escape():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
from recharge_ai_task import followup_queue as fq
from recharge_ai_task.timeline_ui import UpcomingTimelineDialog

tmp = config_dir()
claude_path = tmp / "11111111-1111-4111-8111-111111111111.jsonl"
claude_path.write_text("{}")
claude_chat = Target(
    "session", "11111111-1111-4111-8111-111111111111", "Claude Chat",
    instance=str(tmp), endpoint=str(claude_path), cwd=str(tmp),
    provider="claude", send_prompt=True, send_goal=False,
    task_status="Saved", goal_status="Unavailable",
)
new_chat = Target(
    "new_chat", "22222222-2222-4222-8222-222222222222", "Queued New Chat",
    instance=str(tmp), cwd=str(tmp), provider="codex",
    task_status="Queued", goal_status="No goal", send_prompt=True, send_goal=False,
    new_chat={"prompt": "Start work"},
)
target_ui.discover_targets = lambda: Inventory([a, claude_chat, new_chat], providers=("codex", "claude"), installed_providers=("codex", "claude"))

w = make()
try:
    assert "Ctrl+Shift+T" in (w.timeline_button.get_tooltip_text() or "")
    w.update_recipient(a)
    w.update_recipient(claude_chat)
    w.update_recipient(new_chat)
    fq.add_followup(a, kind="message", text="After turn task")

    w.timeline_button.clicked()
    w.flush_storage_worker(timeout=2.0)
    pump(w)
    dlg = w.timeline_dialog
    assert isinstance(dlg, UpcomingTimelineDialog) and not dlg.closed
    view = dlg.timeline_view
    # Reuse existing window instance.
    assert w.open_timeline() is dlg

    assert len(view.rows) >= 3
    ops = {r.operation_label for r in view.rows}
    assert "Send message" in ops or "Push native queue" in ops
    assert "Create chat" in ops

    view.provider_filter.set_active_id("claude"); pump(w)
    assert view.rows and all(r.provider == "claude" for r in view.rows)

    view.provider_filter.set_active_id("all")
    view.refresh_button.clicked(); pump(w)
    assert any(r.provider == "codex" for r in view.rows)

    # Escape closes dialog.
    esc = Gdk.EventKey()
    esc.type = Gdk.EventType.KEY_PRESS
    esc.keyval = Gdk.KEY_Escape
    esc.state = 0
    assert dlg._on_key_press(dlg, esc) is True
    assert dlg.closed is True
finally:
    w.destroy()
''')


def test_ping_timeline_labels_distinguish_scheduled_forecast_and_unknown_times():
    from dataclasses import replace
    now=1_700_000_000.0
    ping=_task('ping:one',op=TaskOperationKind.QUOTA_PING,state=TaskLifecycleState.QUEUED,scheduled_at=now+600,source='ping')
    assert build_timeline_rows([ping],now=now)[0].when_text.startswith('Scheduled: ')
    assert build_timeline_rows([replace(ping,timing_kind='forecast')],now=now)[0].when_text.startswith('Forecast: ')
    unknown=replace(ping,timing_kind='forecast',scheduled_at=None,state=TaskLifecycleState.WAITING_FOR_CONDITIONS)
    assert build_timeline_rows([unknown],now=now)[0].when_text=='Awaiting quota observation'
    assert build_timeline_rows([replace(ping,scheduled_at=now-1)],now=now)[0].when_text=='Due; awaiting scheduler'


@pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS')!='1',reason='Requires isolated GTK/X11')
def test_upcoming_timeline_shows_quota_pings_with_provider_and_pool_filtering():
    from test_monitoring_status_ui import run_gui
    run_gui(r'''
from recharge_ai_task.pings import PingConfig,PingStore
store=PingStore()
store.save(PingConfig(id='timeline-ping',provider='antigravity',label='Prime selected pool',quota_group='Claude/GPT',next_run_at=time.time()+3600))
w=make()
try:
    w.timeline_button.clicked();w.flush_storage_worker(timeout=2);pump(w)
    view=w.timeline_dialog.timeline_view
    row=next(row for row in view.rows if row.task_id=='ping:timeline-ping')
    assert row.operation_label=='Quota ping' and row.provider=='antigravity'
    assert 'Claude/GPT' in row.conditions_text and row.when_text.startswith('Forecast: ')
    view.provider_filter.set_active_id('antigravity');pump(w)
    assert any(row.task_id=='ping:timeline-ping' for row in view.rows)
    view.provider_filter.set_active_id('codex');pump(w)
    assert all(row.task_id!='ping:timeline-ping' for row in view.rows)
    assert store.get('timeline-ping').ping_count==0
finally:w.destroy()
''')


@pytest.mark.parametrize('source,state,conditions,prefix', [
    ('recovery',TaskLifecycleState.WAITING_FOR_CONDITIONS,('Provider paused','Waiting for quota reset'),'Paused · time unknown'),
    ('recovery',TaskLifecycleState.WAITING_FOR_CONDITIONS,('Waiting for quota reset',),'Forecast: '),
    ('recovery',TaskLifecycleState.WAITING_FOR_CONDITIONS,('Waiting for backoff',),'Not before '),
    ('new_chat',TaskLifecycleState.WAITING_FOR_CONDITIONS,('Waiting for grace period',),'Not before '),
    ('followup',TaskLifecycleState.QUEUED,('Waiting for quota reset','Waiting for idle session'),'After work · time unknown'),
    ('recovery',TaskLifecycleState.READY,('Ready',),'Ready · time unknown'),
    ('recovery',TaskLifecycleState.UNCERTAIN,('Needs inspection',),'Needs inspection'),
])
def test_conditional_timeline_never_presents_a_precise_execution_promise(source,state,conditions,prefix):
    now=1_700_000_000.0
    task=_task('conditional',source=source,state=state,conditions=conditions,scheduled_at=now+600)
    row,=build_timeline_rows([task],now=now)
    assert row.when_text.startswith(prefix)
    if 'unknown' in prefix:
        assert 'In 10m' not in row.when_text
        assert 'not a confirmed execution time' in row.tooltip_text


def test_timeline_dependency_parents_preserve_all_edges_and_filter_context():
    from dataclasses import replace
    from recharge_ai_task.timeline_ui import timeline_parent_ids
    first=_task('first',provider='claude',state=TaskLifecycleState.UNCERTAIN,title='Prerequisite')
    second=replace(_task('second',source='followup'),depends_on=('first','missing'))
    third=replace(_task('third',source='followup'),queue_after='second')
    rows=build_timeline_rows([third,second,first],now=1000)
    assert timeline_parent_ids(rows)=={'second':'first','third':'second'}
    child=next(r for r in rows if r.task_id=='second')
    assert 'Uncertain' in child.conditions_text and 'Missing prerequisite: missing' in child.conditions_text
    assert child.when_text=='After prerequisites · time unknown'
    filtered=build_timeline_rows([first,second,third],provider_filter='codex',now=1000)
    assert timeline_parent_ids(filtered)=={'third':'second'}
    assert 'outside provider filter' in filtered[0].conditions_text
    cyclic=build_timeline_rows([replace(first,depends_on=('second',)),second],now=1000)
    parents=timeline_parent_ids(cyclic)
    assert not (parents.get('first')=='second' and parents.get('second')=='first')
    ping=replace(_task('ping',source='ping'),operation=TaskOperationKind.QUOTA_PING,depends_on=('first',))
    assert 'ping' not in timeline_parent_ids(build_timeline_rows([first,ping],now=1000))


@pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS')!='1',reason='Requires isolated GTK/X11')
def test_timeline_tree_nests_dependencies_and_preserves_user_collapse():
    from test_monitoring_status_ui import run_gui
    run_gui(r'''
from dataclasses import replace
from recharge_ai_task.scheduler.lifecycle import ScheduledTask,TaskOperationKind,TaskLifecycleState
from recharge_ai_task.timeline_ui import UpcomingTimelineView
import subprocess
w=make()
window=Gtk.Window()
view=UpcomingTimelineView()
window.add(view);window.set_default_size(1200,450)
def task(key,source='followup'):
    return ScheduledTask(key,TaskOperationKind.SEND_MESSAGE,TaskLifecycleState.QUEUED,'codex','','chat','A chat',source=source)
first=replace(task('one'),title='A very long chat title that should not hide the intended action ' * 3)
second=replace(task('two'),depends_on=('one',))
third=replace(task('three'),queue_after='two')
ping=replace(task('ping','ping'),operation=TaskOperationKind.QUOTA_PING,session_key='ping')
try:
    window.show_all();view.apply_tasks([first,second,third,ping],now=1000);pump(w)
    paths={}
    view.store.foreach(lambda model,path,it,*_:paths.update({model[it][8]:path.copy()}))
    assert paths['two'].get_depth()==paths['one'].get_depth()+1
    assert paths['three'].get_depth()==paths['two'].get_depth()+1
    assert paths['group:Messages & goals'].get_depth()==1 and paths['group:Quota pings'].get_depth()==1
    assert paths['one'].get_depth()==2 and paths['ping'].get_depth()==2
    assert paths['one'].get_indices()[:-1]==paths['group:Messages & goals'].get_indices()
    assert paths['ping'].get_indices()[:-1]==paths['group:Quota pings'].get_indices()
    assert len(paths)==6
    assert list(view.store[paths['one']])[2:4]==['Send message',first.title]
    assert first.title in view.store[paths['one']][6] and 'Operation: Send message' in view.store[paths['one']][6]
    assert list(view.store[paths['ping']])[2:4]==['Quota ping','A chat']
    column=view.tree.get_expander_column()
    title_cell,action_cell=column.get_cells()
    column.cell_set_cell_data(view.store,view.store.get_iter(paths['group:Messages & goals']),False,True)
    assert title_cell.get_property('weight')==700 and not action_cell.get_property('visible')
    column.cell_set_cell_data(view.store,view.store.get_iter(paths['one']),False,False)
    assert title_cell.get_property('weight')==400 and action_cell.get_property('visible')
    assert [column.get_title() for column in view.tree.get_columns()]==['Action','When','Provider','State','Conditions']
    assert len(view.rows)==4 and view.summary_label.get_text().startswith('4 upcoming operations')
    if os.environ.get('RECHARGE_TIMELINE_SCREENSHOT'):
        image=Gdk.pixbuf_get_from_window(window.get_window(),0,0,window.get_allocated_width(),window.get_allocated_height())
        assert image and image.savev(os.environ['RECHARGE_TIMELINE_SCREENSHOT'],'png',[],[])
    view.tree.grab_focus();view.tree.set_cursor(paths['one'],view.tree.get_expander_column(),False)
    xid=str(window.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True,timeout=5);pump(w)
    rect=view.tree.get_cell_area(paths['one'],view.tree.get_expander_column())
    origin=view.tree.get_bin_window().get_origin();x,y=origin[-2:]
    subprocess.run(['xdotool','mousemove',str(x+rect.x-10),str(y+rect.y+rect.height//2),'click','1'],check=True,timeout=5);pump(w)
    assert not view.tree.row_expanded(paths['one'])
    view.apply_tasks([first,second,third,ping],now=1000);pump(w)
    assert not view.tree.row_expanded(paths['one'])
    view.tree.collapse_row(paths['group:Quota pings'])
    view.provider_filter.set_active_id('claude');pump(w)
    view.provider_filter.set_active_id('all');pump(w)
    paths={}
    view.store.foreach(lambda model,path,it,*_:paths.update({model[it][8]:path.copy()}))
    assert not view.tree.row_expanded(paths['one'])
    assert not view.tree.row_expanded(paths['group:Quota pings'])
    view.tree.grab_focus();view.tree.set_cursor(paths['one']);pump(w)
    assert view.tree.has_focus()
    subprocess.run(['xdotool','key','plus'],check=True,timeout=5);pump(w)
    assert view.tree.row_expanded(paths['one'])
finally:window.destroy();w.destroy()
''')
