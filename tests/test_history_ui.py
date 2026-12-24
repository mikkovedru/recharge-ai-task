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
