"""Unit and Xvfb GTK GUI tests for explicit follow-up queue cancellation status UI."""
from __future__ import annotations

import os

import pytest

from recharge_ai_task.followup_store import FollowUpItem
from recharge_ai_task.followup_ui_helpers import (
    CancellationStatusInfo,
    followup_cancellation_header_note,
    followup_cancellation_info,
    followup_item_tooltip,
    followup_row_strip_content,
)
from recharge_ai_task.provider_registry import provider_capabilities

_COLORS = {
    "success": "#137333",
    "warning": "#b06000",
    "error": "#b3261e",
}


def _item(item_id: str, status: str, *, provider: str = "codex", text: str = "Next step") -> FollowUpItem:
    return FollowUpItem(
        id=item_id,
        target_key="thread:/tmp:1",
        provider=provider,
        kind="message",
        trigger="after_turn",
        text=text,
        delivery_mode="native" if status == "native_queued" else "watched",
        position=0,
        status=status,
    )


def test_cancellation_info_covers_every_queue_state():
    queued = followup_cancellation_info(_item("1", "queued"))
    assert isinstance(queued, CancellationStatusInfo)
    assert queued.code == "local_cancel"
    assert queued.badge_text == "Cancellable locally"
    assert queued.tone == "neutral"
    assert queued.action_label == "Cancel"
    assert queued.remote_cancel_supported is False

    dispatching = followup_cancellation_info(_item("2", "dispatching"))
    assert dispatching.code == "in_flight_locked"
    assert dispatching.badge_text == "In flight (locked)"
    assert dispatching.tone == "info"
    assert dispatching.action_label == "Delete"

    # Codex native_queue_cancellation=False in PROVIDER_REGISTRY.
    assert provider_capabilities("codex").native_queue_cancellation is False
    native_ro = followup_cancellation_info(_item("3", "native_queued", provider="codex"))
    assert native_ro.code == "native_unverified_cancel"
    assert native_ro.badge_text == "In provider queue (cannot cancel remotely)"
    assert native_ro.tone == "warning"
    assert native_ro.action_label == "Stop tracking"
    assert native_ro.remote_cancel_supported is False
    assert "does not support remote queue cancellation" in native_ro.tooltip
    assert "may still run" in native_ro.tooltip

    native_rw = followup_cancellation_info(
        _item("4", "native_queued", provider="codex"),
        native_queue_cancellation=True,
    )
    assert native_rw.code == "native_cancellable"
    assert native_rw.badge_text == "In provider queue (cancellable)"
    assert native_rw.tone == "info"
    assert native_rw.action_label == "Cancel"
    assert native_rw.remote_cancel_supported is True

    uncertain = followup_cancellation_info(_item("5", "uncertain"))
    assert uncertain.code == "uncertain_stop_tracking"
    assert uncertain.badge_text == "Uncertain (stop tracking only)"
    assert uncertain.tone == "error"
    assert uncertain.action_label == "Stop tracking"
    assert "cannot confirm or cancel" in uncertain.tooltip

    for terminal in ("sent", "failed"):
        hist = followup_cancellation_info(_item(f"h-{terminal}", terminal))
        assert hist.code == "local_history"
        assert hist.badge_text == "Local history"
        assert hist.tone == "muted"
        assert hist.action_label == "Delete"


def test_cancellation_header_note_and_tooltip_integration():
    items = [
        _item("1", "queued"),
        _item("2", "native_queued"),
        _item("3", "uncertain"),
    ]
    note = followup_cancellation_header_note(items, _COLORS)
    assert "1 cannot cancel remotely" in note
    assert "1 unconfirmed" in note

    strip = followup_row_strip_content(items, items[:2], "uncertain", _COLORS)
    assert "1 cannot cancel remotely" in strip["header_markup"]
    assert "1 unconfirmed" in strip["header_markup"]

    tip = followup_item_tooltip(items[1])
    assert "Cancellation: In provider queue (cannot cancel remotely)" in tip


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_queue_rows_render_cancellation_badges_and_tones():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
from recharge_ai_task import followup_queue as fq
codex_chat = replace(a, title="Cancel Status", send_prompt=True, send_goal=False)
target_ui.discover_targets = lambda: Inventory(
    [codex_chat], providers=("codex",), installed_providers=("codex",))
w = make()
p = w.recipient_panel
try:
    w.update_recipient(codex_chat)
    w._apply_inventory(target_ui.discover_targets()); pump(w)

    q_item = fq.add_followup(codex_chat, text="Queued step")
    d_item = fq.add_followup(codex_chat, text="Dispatching step")
    n_item = fq.add_followup(codex_chat, text="Native step")
    u_item = fq.add_followup(codex_chat, text="Uncertain step")
    s_item = fq.add_followup(codex_chat, text="Sent step")
    assert fq._claim_item(d_item.id) is not None
    fq._finish_item(n_item.id, status="native_queued", native_id="sub-1")
    fq._finish_item(u_item.id, status="uncertain", detail="check chat")
    fq._finish_item(s_item.id, status="sent", detail="done")

    p.select_recipient(codex_chat.key)
    p.editor_tabs.set_current_page(1)
    w._followups_changed(); pump(w)

    expected = {
        q_item.id: ("Cancellable locally", "cancel-tone-neutral"),
        d_item.id: ("In flight (locked)", "cancel-tone-info"),
        n_item.id: ("In provider queue (cannot cancel remotely)", "cancel-tone-warning"),
        u_item.id: ("Uncertain (stop tracking only)", "cancel-tone-error"),
        s_item.id: ("Local history", "cancel-tone-muted"),
    }
    for item_id, (label_text, tone_class) in expected.items():
        row = p.followup_item_rows[item_id]
        assert row.cancellation_label.get_text() == label_text
        assert row.cancellation_label.get_style_context().has_class(tone_class)
        assert row.cancellation_label.get_tooltip_text()
        assert f"Cancellation: {label_text}" in (row.get_tooltip_text() or "")

    assert "1 cannot cancel remotely" in p.rows[codex_chat.key].followup_header.get_text()
    assert "1 unconfirmed" in p.rows[codex_chat.key].followup_header.get_text()
finally:
    w.destroy()
''')
