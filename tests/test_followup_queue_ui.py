"""GTK GUI tests for follow-up queue UI and distinct chat/window/queued presentation."""
from __future__ import annotations

import os
import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")


def test_chat_distinction_badges_followup_strip_and_single_row_per_chat():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
tmp = config_dir()

agy_session = Target(
    "session", "11111111-1111-4111-8111-111111111111", "Shared Title",
    instance=str(tmp), endpoint=str(tmp / "agy.db"), cwd=str(tmp),
    provider="antigravity", project_name="Demo",
    task_status="Idle", goal_status="No goal", last_active_at=1700000000,
    send_prompt=False, send_goal=False,
)
(tmp / "agy.db").write_text("db")
agy_window = Target(
    "window", "9999", "Shared Title",
    instance=":0:1234", pid=1234,
    provider="antigravity", project_name="Demo",
    task_status="Idle", goal_status="No goal", last_active_at=1700000000,
    send_prompt=False, send_goal=False,
)
codex_chat = replace(a, title="Codex Main", send_prompt=False, send_goal=False)
new_chat = Target(
    "new_chat", "22222222-2222-4222-8222-222222222222", "Fresh Feature",
    instance=str(tmp), cwd=str(tmp), provider="codex", project_name="Demo",
    task_status="Queued", goal_status="No goal", last_active_at=1700000100,
    send_prompt=True, send_goal=False,
)
claude_chat = Target(
    "session", "33333333-3333-4333-8333-333333333333", "Claude Helper",
    instance=str(tmp), endpoint=str(tmp / "claude.jsonl"), cwd=str(tmp),
    provider="claude", project_name="Demo",
    task_status="Saved", goal_status="Unavailable", last_active_at=1700000200,
    send_prompt=False, send_goal=False,
)
(tmp / "claude.jsonl").write_text("{}")

target_ui.discover_targets = lambda: Inventory(
    [agy_window, agy_session, codex_chat, new_chat, claude_chat],
    providers=("codex", "antigravity", "claude"),
    installed_providers=("codex", "antigravity", "claude"),
)
target_ui.fetch_antigravity_quota=lambda _:Quota('fixture',RateWindow(10,300,9999999999),None,False)
w = make()
p = w.recipient_panel
try:
    for item in (agy_window, agy_session, codex_chat, new_chat, claude_chat):
        w.update_recipient(item)
    w._apply_inventory(target_ui.discover_targets()); pump(w)

    # Available chats renders [Window] and [New chat] tags to distinguish identical titles.
    col = w.title_column
    cell = col.get_cells()[0]
    rendered_titles = {}
    for row in w.filtered:
        col.cell_set_cell_data(w.filtered, row.iter, False, False)
        rendered_titles[row[17]] = cell.get_property("text")
    assert rendered_titles[agy_window.key].startswith("[Window] Shared Title")
    assert rendered_titles[agy_session.key] == "Shared Title"
    assert rendered_titles[new_chat.key].startswith("[New chat] Fresh Feature")

    # Disabled Resume goal rows hide the checkbox and render an unmistakable ⊘ marker (both selected and unselected).
    goal_col = w.table_layout.columns["send_goal"][0]
    toggle_cell, unavailable_cell = goal_col.get_cells()
    for target_item, expect_avail in ((agy_window, False), (claude_chat, False), (agy_session, True), (codex_chat, True)):
        row_it = next(r.iter for r in w.filtered if r[17] == target_item.key)
        goal_col.cell_set_cell_data(w.filtered, row_it, False, False)
        assert toggle_cell.get_property("visible") is expect_avail
        assert toggle_cell.get_property("activatable") is expect_avail
        assert unavailable_cell.get_property("visible") is (not expect_avail)
        if not expect_avail:
            assert unavailable_cell.get_property("text") == "⊘"

    # Targets & actions cards show distinct kind pills for Window and New chat, hidden for regular chats.
    assert p.rows[agy_window.key].kind_badge.get_visible() and p.rows[agy_window.key].kind_badge.get_text() == "Window"
    assert p.rows[new_chat.key].kind_badge.get_visible() and p.rows[new_chat.key].kind_badge.get_text() == "New chat"
    assert not p.rows[agy_session.key].kind_badge.get_visible()
    assert not p.rows[codex_chat.key].kind_badge.get_visible()
    assert not p.rows[codex_chat.key].followup_box.get_visible()

    # Add two follow-ups to codex_chat (one native message, one watched goal).
    # Must NOT duplicate rows in Available chats or Targets & actions!
    row_count_before = len(w.store)
    card_count_before = len(p.rows)
    fq.add_followup(codex_chat, kind="message", text="Run regression tests", trigger="after_turn")
    fq.add_followup(codex_chat, kind="goal", text="Refactor error handling", trigger="after_goal")
    w._followups_changed(); pump(w)

    assert len(w.store) == row_count_before
    assert len(p.rows) == card_count_before

    # Available chats now displays inline queued badge on the chat's single row.
    it = next(r.iter for r in w.filtered if r[17] == codex_chat.key)
    col.cell_set_cell_data(w.filtered, it, False, False)
    assert "↳ 2 queued" in cell.get_property("text")

    # Card displays separated Zone 1 (Recovery off) and Zone 2 (Follow-Up Queue Strip).
    card = p.rows[codex_chat.key]
    assert card.passive_badge.get_visible() and card.passive_badge.get_text() == "Recovery off"
    assert card.followup_box.get_visible()
    assert "Queued next (2)" in card.followup_header.get_text()
    assert "Hybrid (Codex + Watch)" in card.followup_header.get_text()
    strip_text = card.followup_items_label.get_text()
    assert "#1" in strip_text and "Run regression tests" in strip_text
    assert "#2" in strip_text and "Refactor error handling" in strip_text
    assert card.health_ok is True  # Follow-up queue keeps recovery-off chat healthy!

    # Clicking Manage on the card jumps directly to Tab 1 (Queued next) for that chat.
    assert p.editor_tabs.get_current_page() == 0
    card.followup_manage.clicked(); pump(w)
    assert p.selected_key == codex_chat.key
    assert p.editor_tabs.get_current_page() == 1
    assert p.followup_tab_label.get_text() == "Queued next (2)"
finally:
    w.destroy()
''')


def test_followup_editor_keyboard_crud_provider_capabilities_and_responsive_layout():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
tmp = config_dir()

codex_chat = replace(a, title="Codex Flow", send_prompt=True, send_goal=False)
claude_chat = Target(
    "session", "44444444-4444-4444-8444-444444444444", "Claude Flow",
    instance=str(tmp), endpoint=str(tmp / "claude2.jsonl"), cwd=str(tmp),
    provider="claude", project_name="Demo",
    task_status="Saved", goal_status="Unavailable", last_active_at=1700000300,
    send_prompt=False, send_goal=False,
)
(tmp / "claude2.jsonl").write_text("{}")
win_target = Target(
    "window", "8888", "Desktop Window",
    instance=":0:888", pid=888, provider="codex", project_name="Demo",
    send_prompt=False, send_goal=False,
)

target_ui.discover_targets = lambda: Inventory(
    [codex_chat, claude_chat, win_target],
    providers=("codex", "claude"),
    installed_providers=("codex", "claude"),
)
w = make()
p = w.recipient_panel
send_calls = []
w.send = lambda *_: send_calls.append(True)
try:
    for item in (codex_chat, claude_chat, win_target):
        w.update_recipient(item)
    w._apply_inventory(target_ui.discover_targets()); pump(w)

    # Bordered tabs check and window minimum size constraint (<= 1120x820).
    assert p.editor_tabs.get_show_border() is True
    assert p.editor_tabs.get_style_context().has_class("target-editor-tabs")
    min_size, _nat = w.get_preferred_size()
    assert min_size.width <= 1120 and min_size.height <= 820, (min_size.width, min_size.height)

    # Select Codex chat and switch to Queued next tab.
    p.select_recipient(codex_chat.key)
    p.editor_tabs.set_current_page(1); pump(w)
    assert p.followup_composer.get_sensitive()
    assert p.followup_native.get_visible() and p.followup_native.get_active()

    # Add item #1 via Ctrl+Enter inside followup_text (must NOT trigger Send now!).
    p.followup_text_buffer.set_text("First queued message")
    event = Gdk.EventKey()
    event.type = Gdk.EventType.KEY_PRESS
    event.keyval = Gdk.KEY_Return
    event.state = Gdk.ModifierType.CONTROL_MASK
    handled = p._followup_text_keypress(p.followup_text, event)
    pump(w)
    assert handled is True
    assert not send_calls
    items = fq.list_followups(codex_chat.key)
    assert len(items) == 1 and items[0].text == "First queued message" and items[0].delivery_mode == "native"

    # Switch Kind to Goal -> trigger auto-switches to after_goal and Codex native checkbox hides!
    p.followup_kind.set_active_id("goal"); pump(w)
    assert p.followup_trigger.get_active_id() == "after_goal"
    assert not p.followup_native.get_visible()
    p.followup_text_buffer.set_text("Second queued goal")
    p.followup_add_button.clicked(); pump(w)
    items = fq.list_followups(codex_chat.key)
    assert len(items) == 2 and items[1].kind == "goal" and items[1].delivery_mode == "watched"

    # Reorder: move second item up.
    second_id = items[1].id
    p.followup_item_rows[second_id].up_button.clicked(); pump(w)
    reordered = fq.list_followups(codex_chat.key)
    assert reordered[0].id == second_id

    # Edit first item, then save edit.
    p.followup_item_rows[second_id].edit_button.clicked(); pump(w)
    assert p.editing_followup_id == second_id
    assert p.followup_cancel_edit_button.get_visible()
    p.followup_text_buffer.set_text("Edited queued goal")
    p.followup_add_button.clicked(); pump(w)
    assert fq.get_followup(second_id).text == "Edited queued goal"
    assert p.editing_followup_id is None

    # Mark an item failed -> Retry button appears, health turns unhealthy, then Retry restores it.
    fq._finish_item(second_id, status="failed", detail="Simulated failure")
    w._followups_changed(); pump(w)
    assert "⚠" in p.followup_tab_label.get_text()
    assert p.rows[codex_chat.key].health_ok is False
    p.followup_item_rows[second_id].retry_button.clicked(); pump(w)
    assert fq.get_followup(second_id).status == "queued"

    # Mark an item sent -> Clear finished removes it.
    fq._finish_item(second_id, status="sent", detail="Delivered", dispatched=True)
    w._followups_changed(); pump(w)
    assert p.followup_clear_button.get_visible()
    p.followup_clear_button.clicked(); pump(w)
    assert len(fq.list_followups(codex_chat.key)) == 1

    # Delete remaining item.
    rem_id = fq.list_followups(codex_chat.key)[0].id
    p.followup_item_rows[rem_id].delete_button.clicked(); pump(w)
    assert fq.list_followups(codex_chat.key) == []
    assert p.followup_empty_label.get_visible()

    # Claude chat: no Goal option, no Codex native checkbox.
    p.select_recipient(claude_chat.key); pump(w)
    claude_kinds = [row[1] for row in p.followup_kind.get_model()]
    assert claude_kinds == ["message"]
    assert not p.followup_native.get_visible()
    assert "Claude Code" in p.followup_banner.get_text()

    # Window target: composer disabled, read-only grey appearance, passive tab pill, and clear unsupported banner shown.
    p.select_recipient(win_target.key); pump(w)
    assert not p.followup_composer.get_sensitive()
    assert not p.followup_text.get_editable()
    assert p.followup_text.get_style_context().has_class("inherited-message")
    assert p.followup_tab_header.get_style_context().has_class("editor-tab-passive")
    assert "Window targets" in p.followup_banner.get_text()

    # Verify responsive sizing and theme-adaptive tab label colors in both light and dark Adwaita themes.
    p.select_recipient(codex_chat.key)
    for dark in (False, True):
        Gtk.Settings.get_default().set_property("gtk-theme-name", "Adwaita")
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", dark)
        for width, height in ((1920, 1080), (1120, 820)):
            w.resize(width, height); pump(w)
            min_s, _ = w.get_preferred_size()
            assert min_s.width <= 1120 and min_s.height <= 820
        expected_color = "#73d99b" if dark else "#137333"
        assert expected_color in p.recovery_tab_label.get_label(), (dark, p.recovery_tab_label.get_label())
finally:
    w.destroy()
''')


def test_followup_list_empty_state_five_row_fit_and_divider_resize():
    run_gui(r"""
from types import SimpleNamespace

from recharge_ai_task import followup_queue as fq
tmp = config_dir()
codex_chat = replace(a, title="List Layout", send_prompt=True, send_goal=False)
target_ui.discover_targets = lambda: Inventory(
    [codex_chat], providers=("codex",), installed_providers=("codex",))
w = make()
p = w.recipient_panel
try:
    w.update_recipient(codex_chat)
    w._apply_inventory(target_ui.discover_targets()); pump(w)
    p.select_recipient(codex_chat.key)
    p.editor_tabs.set_current_page(1); pump(w)

    # Empty: no list area or divider is allocated; explanation and composer show.
    assert not p.followup_list_scroller.get_visible()
    assert not p.followup_resize_handle.get_visible()
    assert p.followup_empty_label.get_visible()
    assert p.followup_composer.get_visible()
    assert p.followup_list_scroller.get_allocated_height() <= 2
    assert p.list_scroller.get_allocated_height() > p.rows[codex_chat.key].get_allocated_height()

    # Six items: list appears auto-fitted to five rows; a scrollbar takes over.
    for n in range(6):
        fq.add_followup(codex_chat, kind="message", text=f"Queued step {n + 1}", delivery_mode="watched")
    p._render_followup_editor(codex_chat, editable=True); pump(w)
    assert p.followup_list_scroller.get_visible() and p.followup_resize_handle.get_visible()
    assert not p.followup_empty_label.get_visible()
    def expected_height():
        width = p.followup_list.get_allocated_width()
        return sum(row.get_preferred_height_for_width(width)[1] for row in p.followup_list.get_children()[:5]) + 6
    list_h = p.followup_list_scroller.get_allocated_height()
    assert abs(list_h - expected_height()) <= 2, (list_h, expected_height())
    assert p.followup_list_scroller.get_vscrollbar().get_visible()

    # Dragging the divider sticks across refreshes with more items.
    handle = p.followup_resize_handle
    p._followup_resize_press(handle, SimpleNamespace(button=1, type=Gdk.EventType.BUTTON_PRESS, count=1, y_root=100))
    p._followup_resize_motion(handle, SimpleNamespace(y_root=170))
    p._followup_resize_release(handle, SimpleNamespace())
    pump(w)
    assert p.followup_list_user_sized
    dragged = p.followup_list_scroller.get_allocated_height()
    assert dragged > list_h + 30, (dragged, list_h)
    fq.add_followup(codex_chat, kind="message", text="Queued step 7", delivery_mode="watched")
    p._render_followup_editor(codex_chat, editable=True); pump(w)
    assert abs(p.followup_list_scroller.get_allocated_height() - dragged) <= 12, (
        p.followup_list_scroller.get_allocated_height(), dragged)

    # Double-clicking the divider resets to the automatic five-row fit.
    double_click = Gdk.EventButton()
    double_click.type = Gdk.EventType.DOUBLE_BUTTON_PRESS
    double_click.button = 1
    double_click.y_root = 300
    p._followup_resize_press(handle, SimpleNamespace(button=1, type=Gdk.EventType.BUTTON_PRESS, y_root=300))
    assert handle.has_grab()
    p._followup_resize_press(handle, double_click)
    pump(w)
    assert not p.followup_list_user_sized
    assert not handle.has_grab()
    reset_h = p.followup_list_scroller.get_allocated_height()
    assert abs(reset_h - expected_height()) <= 2, (reset_h, expected_height())

    p._followup_resize_hover(handle, None, True)
    assert handle.get_state_flags() & Gtk.StateFlags.PRELIGHT
    p._followup_resize_hover(handle, None, False)
    assert not handle.get_state_flags() & Gtk.StateFlags.PRELIGHT

    before_key = p.followup_list_height
    p._followup_resize_key(handle, SimpleNamespace(keyval=Gdk.KEY_Down, state=Gdk.ModifierType.SHIFT_MASK))
    assert p.followup_list_user_sized
    assert p.followup_list_height == before_key + 48
finally:
    w.destroy()
""")


def test_native_queued_and_uncertain_require_stop_tracking_confirmation():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq, recipient_ui
codex_chat = replace(a, title="Codex Tracking", send_prompt=True, send_goal=False)
target_ui.discover_targets = lambda: Inventory(
    [codex_chat], providers=("codex",), installed_providers=("codex",))
w = make()
p = w.recipient_panel
try:
    w.update_recipient(codex_chat)
    w._apply_inventory(target_ui.discover_targets()); pump(w)

    native_item = fq.add_followup(codex_chat, text="Native queued msg")
    uncertain_item = fq.add_followup(codex_chat, text="Uncertain msg")
    queued_item = fq.add_followup(codex_chat, text="Normal queued msg")
    dispatching_item = fq.add_followup(codex_chat, text="Sending msg")
    fq._finish_item(native_item.id, status="native_queued", native_id="sub-9", detail="Queued natively in Codex (sub-9)")
    fq._finish_item(uncertain_item.id, status="uncertain", detail="Inspect chat before retrying")
    assert fq._claim_item(dispatching_item.id) is not None

    p.select_recipient(codex_chat.key)
    p.editor_tabs.set_current_page(1); pump(w)

    native_row = p.followup_item_rows[native_item.id]
    uncertain_row = p.followup_item_rows[uncertain_item.id]
    queued_row = p.followup_item_rows[queued_item.id]
    dispatching_row = p.followup_item_rows[dispatching_item.id]

    assert not hasattr(native_row, "delete_button")
    assert native_row.stop_tracking_button.get_label() == "Stop tracking"
    native_tip = native_row.stop_tracking_button.get_tooltip_text()
    assert "does not support remote queue cancellation" in native_tip
    assert "may still run" in native_tip

    assert not hasattr(uncertain_row, "delete_button")
    assert uncertain_row.stop_tracking_button.get_label() == "Stop tracking"
    assert "cannot confirm or cancel" in uncertain_row.stop_tracking_button.get_tooltip_text()

    assert hasattr(queued_row, "delete_button") and not hasattr(queued_row, "stop_tracking_button")
    assert not hasattr(dispatching_row, "delete_button") and not hasattr(dispatching_row, "stop_tracking_button")

    # Verify dialog defaults safely to Cancel and shows non-cancellation warnings.
    for item_obj, expected_phrase in (
        (fq.get_followup(native_item.id), "Codex does not support remote queue cancellation"),
        (fq.get_followup(uncertain_item.id), "cannot confirm or cancel"),
    ):
        dlg = recipient_ui.StopTrackingDialog(p, item_obj)
        try:
            assert dlg.get_focus() is dlg.cancel_button
            assert dlg.cancel_button.has_default()
            labels = [c.get_text() for c in dlg.get_content_area().get_children() if isinstance(c, Gtk.Label)]
            assert any(expected_phrase in text for text in labels), labels
        finally:
            dlg.destroy()

    # Direct delete call refuses native_queued and shows warning feedback.
    p._delete_followup(native_item.id); pump(w)
    assert fq.get_followup(native_item.id) is not None
    assert "Stop tracking" in p._followup_feedback_text

    # Declining confirmation leaves both items tracked.
    confirm_calls = []
    confirmed = {"ok": False}
    def fake_confirm(item):
        confirm_calls.append((item.id, item.status))
        return confirmed["ok"]
    p._confirm_stop_tracking = fake_confirm

    p.followup_item_rows[native_item.id].stop_tracking_button.clicked(); pump(w)
    p.followup_item_rows[uncertain_item.id].stop_tracking_button.clicked(); pump(w)
    assert confirm_calls == [(native_item.id, "native_queued"), (uncertain_item.id, "uncertain")]
    assert fq.get_followup(native_item.id) is not None
    assert fq.get_followup(uncertain_item.id) is not None

    # Confirming removes local tracking for both items.
    confirmed["ok"] = True
    p.followup_item_rows[native_item.id].stop_tracking_button.clicked(); pump(w)
    assert fq.get_followup(native_item.id) is None
    assert "may still run" in p._followup_feedback_text

    p.followup_item_rows[uncertain_item.id].stop_tracking_button.clicked(); pump(w)
    assert fq.get_followup(uncertain_item.id) is None
    assert fq.get_followup(queued_item.id) is not None
    assert fq.get_followup(dispatching_item.id) is not None
finally:
    w.destroy()
''')


def test_queued_sequence_and_manage_show_saved_messages_in_the_selected_chat():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
first=fq.add_followup(a,kind='message',text='First saved queued message',trigger='after_turn')
second=fq.add_followup(b,kind='message',text='Second chat queued message',trigger='after_turn')
w=make();p=w.recipient_panel
try:
    def texts(widget):
        if isinstance(widget,Gtk.Label):return widget.get_text()
        return '\n'.join(texts(child) for child in widget.get_children()) if isinstance(widget,Gtk.Container) else ''
    p.select_recipient(a.key);p.editor_tabs.set_current_page(1);pump(w)
    assert p.followup_list.get_visible() and p.followup_list.get_mapped(), 'Queued sequence list is hidden'
    assert first.id in p.followup_item_rows
    assert p.followup_item_rows[first.id].get_mapped()
    assert 'First saved queued message' in texts(p.followup_list)
    # Manage must route to that card's chat and display its saved sequence.
    p.editor_tabs.set_current_page(0);pump(w)
    adjustment=p.list_scroller.get_vadjustment()
    adjustment.set_value(pos(p.rows[b.key],p.list_container)[1]);pump(w)
    click(p.rows[b.key].followup_manage,w);pump(w)
    assert p.selected_key==b.key and p.editor_tabs.get_current_page()==1
    assert second.id in p.followup_item_rows and p.followup_item_rows[second.id].get_mapped()
    assert 'Second chat queued message' in texts(p.followup_list)
    assert 'First saved queued message' not in texts(p.followup_list)
    y=pos(p.followup_item_rows[second.id],p.editor_scroller)[1]
    assert y<p.editor_scroller.get_allocated_height() and y+p.followup_item_rows[second.id].get_allocated_height()>0, ('Manage scrolled away from the sequence',y)
finally:w.destroy()
''')


def test_original_custom_message_joins_active_queue_sequence_and_single_message_keeps_preview():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
from dataclasses import replace
main=replace(a,send_prompt=True,send_goal=False,custom_prompt='Primary <message>',custom_prompt_once='once-token')
only=replace(b,send_prompt=True,send_goal=False,custom_prompt='Only main message',custom_prompt_once='')
first=fq.add_followup(main,text='First queued follow-up')
second=fq.add_followup(main,text='Second queued follow-up')
w=make();p=w.recipient_panel
try:
    w.update_recipient(main);w.update_recipient(only)
    p.select_recipient(main.key);p.editor_tabs.set_current_page(1);pump(w)
    card=p.rows[main.key]
    assert card.custom_message=='' and 'Primary' not in card.allowance.get_text()
    assert not card.preview.get_visible()
    strip=card.followup_items_label.get_text()
    assert '#1' in strip and '[Original message · Once]' in strip and 'Primary <message>' in strip
    assert '#2' in strip and 'First queued follow-up' in strip
    assert '#3' in strip and 'Second queued follow-up' in strip
    rows=p.followup_list.get_children()
    assert rows[0].item_id=='original_message'
    assert 'Once' in rows[0].heading.get_text()
    assert not p.followup_item_rows[first.id].up_button.get_sensitive()
    assert p.followup_item_rows[second.id].up_button.get_sensitive()
    assert p.followup_item_rows[first.id].meta.get_text().startswith('#2')
    assert p.followup_item_rows[second.id].meta.get_text().startswith('#3')
    rows[0].edit_button.clicked();pump(w)
    assert p.editor_tabs.get_current_page()==0 and p.message.get_editable()
    fq.delete_followup(second.id);fq.delete_followup(first.id);w._followups_changed();pump(w)
    assert not card.followup_box.get_visible()
    assert card.custom_message=='Primary <message>'
    assert 'Primary <message>' in card.allowance.get_text()
    p.select_recipient(only.key);p.editor_tabs.set_current_page(0);pump(w)
    assert p.rows[only.key].custom_message=='Only main message'
    assert 'Only main message' in p.rows[only.key].allowance.get_text()
    assert not p.rows[only.key].followup_box.get_visible()
finally:w.destroy()
''')


def test_inherited_original_message_stays_number_one_when_message_action_is_off():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
from dataclasses import replace
off=replace(a,send_prompt=False,send_goal=False,custom_prompt=None,custom_prompt_once='')
queued=fq.add_followup(off,text='Next message')
w=make();p=w.recipient_panel
try:
    w.update_recipient(off);p.select_recipient(off.key);p.editor_tabs.set_current_page(1);pump(w)
    assert '[Original message · Default · Off]' in p.rows[off.key].followup_items_label.get_text()
    assert '#1' in p.rows[off.key].followup_items_label.get_text()
    assert 'Off' in p.rows[off.key].followup_items_label.get_text()
    assert p.followup_list.get_children()[0].item_id=='original_message'
    assert p.followup_list.get_children()[0].heading.get_text()=='#1 Original message · Default · Off'
    assert p.followup_item_rows[queued.id].meta.get_text().startswith('#2')
finally:w.destroy()
''')


def test_original_queue_row_is_mapped_and_allocated_with_followups():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
from dataclasses import replace
main=replace(a,send_prompt=True,send_goal=False,custom_prompt='Original message',custom_prompt_once='')
fq.add_followup(main,text='Queued follow-up')
w=make();p=w.recipient_panel
try:
    w.update_recipient(main);p.select_recipient(main.key);p.editor_tabs.set_current_page(1);pump(w)
    original=p.followup_list.get_children()[0]
    assert original.item_id=='original_message'
    assert original.get_visible() and original.get_mapped()
    allocation=original.get_allocation()
    assert allocation.width>0 and allocation.height>0, allocation
    assert original.heading.get_text().startswith('#1 Original message')
finally:w.destroy()
''')


def test_unfinished_sequence_numbers_native_failed_and_uncertain_rows_consistently():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
from dataclasses import replace
main=replace(a,send_prompt=True,send_goal=False,custom_prompt='Original message')
native=fq.add_followup(main,text='Native item')
failed=fq.add_followup(main,text='Failed item')
uncertain=fq.add_followup(main,text='Uncertain item')
queued=fq.add_followup(main,text='Queued item')
fq._finish_item(native.id,status='native_queued',native_id='fixture-native')
fq._finish_item(failed.id,status='failed',detail='fixture failure')
fq._finish_item(uncertain.id,status='uncertain',detail='fixture uncertain')
w=make();p=w.recipient_panel
try:
    w.update_recipient(main);p.select_recipient(main.key);p.editor_tabs.set_current_page(1);pump(w)
    rows=p.followup_list.get_children()
    assert rows[0].item_id=='original_message'
    assert p.followup_item_rows[native.id].meta.get_text().startswith('#2')
    assert p.followup_item_rows[failed.id].meta.get_text().startswith('#3')
    assert p.followup_item_rows[uncertain.id].meta.get_text().startswith('#4')
    assert p.followup_item_rows[queued.id].meta.get_text().startswith('#5')
    strip=p.rows[main.key].followup_items_label.get_text()
    assert '#1' in strip and '#2' in strip and '#3' in strip and '+2 more queued' in strip
finally:w.destroy()
''')


def test_removing_a_chat_clears_its_queue_without_affecting_other_chats():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
from recharge_ai_task.scheduler.lifecycle import collect_scheduled_tasks
from dataclasses import replace
first=fq.add_followup(a,kind='message',text='Discard on removal',trigger='after_turn')
other=fq.add_followup(b,kind='message',text='Preserve another chat',trigger='after_turn')
w=make();p=w.recipient_panel
try:
    w.update_recipient(replace(a,custom_prompt='Remove this custom message',custom_prompt_once='once-token'))
    click(p.rows[a.key].remove,w);pump(w)
    assert a.key not in w.selected and fq.get_followup(first.id) is None
    removed=w.targets[a.key]
    assert removed.custom_prompt is None and removed.custom_prompt_once==''
    assert removed.prompt_limit==a.prompt_limit and removed.goal_limit==a.goal_limit
    assert fq.get_followup(other.id) is not None and b.key in w.selected
    assert all(task.task_id!='followup:'+first.id for task in collect_scheduled_tasks())
    w.update_recipient(a);pump(w)
    assert not p.rows[a.key].followup_box.get_visible()
finally:w.destroy()
''')


def test_removing_queued_new_chat_clears_its_initial_message_payload():
    run_gui(r'''
from recharge_ai_task.targets import Target
from dataclasses import replace
tmp=config_dir()
queued=Target('new_chat','new-chat-remove','Queued chat',provider='codex',cwd=str(tmp),
    send_prompt=True,custom_prompt='Initial queued message',custom_prompt_once='initial-token',
    prompt_limit=4,goal_limit=2,
    new_chat={'provider':'codex','cwd':str(tmp),'message':'Initial queued message','goal':'Ship it'})
w=make();p=w.recipient_panel
try:
    w.update_recipient(queued)
    w.remove_recipient(queued.key);pump(w)
    removed=w.targets[queued.key]
    assert removed.custom_prompt is None and removed.custom_prompt_once==''
    assert removed.prompt_limit==4 and removed.goal_limit==2
    assert removed.new_chat=={'provider':'codex','cwd':str(tmp),'message':'','goal':'Ship it'}
finally:w.destroy()
''')


def test_target_queue_removal_preserves_cancelled_or_inflight_work_and_warns_about_provider_work():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
native=fq.add_followup(a,kind='message',text='Provider held',trigger='after_turn')
fq._finish_item(native.id,status='native_queued',native_id='fixture-native')
sending=fq.add_followup(b,kind='message',text='In flight',trigger='after_turn')
assert fq._claim_item(sending.id) is not None
w=make();p=w.recipient_panel
try:
    p.confirm_target_queue_removal=lambda target,items:False
    w.remove_recipient(a.key);pump(w)
    assert a.key in w.selected and fq.get_followup(native.id) is not None
    from recharge_ai_task.recipient_ui import StopTrackingDialog
    dialog=StopTrackingDialog(p,fq.get_followup(native.id),target_title=a.title,item_count=1)
    assert dialog.confirm_button.get_label()=='Remove target'
    assert 'not cancelled' in dialog.confirm_button.get_tooltip_text()
    assert dialog.get_focus() is dialog.cancel_button
    dialog.destroy()
    p.confirm_target_queue_removal=lambda target,items:True
    w.remove_recipient(a.key);pump(w)
    assert a.key not in w.selected and fq.get_followup(native.id) is None
    assert 'was not cancelled' in w.status.text()
    w.remove_recipient(b.key);pump(w)
    assert b.key in w.selected and fq.get_followup(sending.id).status=='dispatching'
    assert 'currently being sent' in w.status.text()
finally:w.destroy()
''')


def test_codex_native_queue_tooltip_omits_space_hint():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    p.select_recipient(a.key);p.editor_tabs.set_current_page(1);pump(w)
    tooltip=p.followup_native.get_tooltip_text()
    assert "native follow-up queue" in tooltip
    assert "Space" not in tooltip
finally:w.destroy()
''')


def test_followup_remove_hover_uses_destructive_colors_with_pointer():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
chat=replace(a,title='Hover queue',send_prompt=True)
target_ui.discover_targets=lambda:Inventory([chat],providers=('codex',),installed_providers=('codex',))
w=make();p=w.recipient_panel
try:
    w.update_recipient(chat);w._apply_inventory(target_ui.discover_targets());pump(w)
    item=fq.add_followup(chat,text='Queued step')
    native=fq.add_followup(chat,text='Native step')
    fq._finish_item(native.id,status='native_queued',native_id='native')
    p.select_recipient(chat.key);p.editor_tabs.set_current_page(1);w._followups_changed();pump(w)
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    Gtk.Settings.get_default().set_property('gtk-enable-animations',False)
    for theme,dark in (('Mint-X',False),('Adwaita',False),('Adwaita',True)):
        settings=Gtk.Settings.get_default();settings.set_property('gtk-theme-name',theme);settings.set_property('gtk-application-prefer-dark-theme',dark);pump(w)
        for item_id,attribute in ((item.id,'delete_button'),(native.id,'stop_tracking_button')):
            button=getattr(p.followup_item_rows[item_id],attribute)
            p.followup_tab_scroller.get_vadjustment().set_value(pos(button,p.followup_tab)[1]-80);pump(w)
            button=getattr(p.followup_item_rows[item_id],attribute)
            p.editor_scroller.get_vadjustment().set_value(pos(button,p.editor_frame)[1]-120);pump(w)
            button=getattr(p.followup_item_rows[item_id],attribute)
            assert button.get_mapped()
            x,y=pos(button,w)
            subprocess.run(['xdotool','mousemove','--window',xid,str(x+button.get_allocated_width()//2),str(y+button.get_allocated_height()//2)],check=True);pump(w)
            assert button.get_state_flags() & Gtk.StateFlags.PRELIGHT,(theme,dark,attribute)
            expected=status_colors(p)['error']
            assert close_color(button.get_style_context().get_background_color(button.get_state_flags()),rgba(expected)),(theme,dark,attribute,button.get_style_context().get_background_color(button.get_state_flags()).to_string(),expected)
            button.set_sensitive(False);pump(w)
            assert not close_color(button.get_style_context().get_background_color(button.get_state_flags()),rgba(expected))
            button.set_sensitive(True)
finally:w.destroy()
''')


def test_followup_auto_fit_tracks_mixed_row_heights_and_width():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
chat=replace(a,title='Mixed queue',send_prompt=True)
target_ui.discover_targets=lambda:Inventory([chat],providers=('codex',),installed_providers=('codex',))
w=make();p=w.recipient_panel
try:
    w.resize(1440,1000);w.update_recipient(chat);w._apply_inventory(target_ui.discover_targets());pump(w)
    items=[fq.add_followup(chat,text='Step '+str(i)) for i in range(3)]
    fq._finish_item(items[1].id,status='native_queued',native_id='native',detail='Long detail words '*20)
    fq._finish_item(items[2].id,status='sent',detail='Done')
    p.select_recipient(chat.key);p.editor_tabs.set_current_page(1);w._followups_changed();pump(w,.7)
    def check_fit():
        rows=p.followup_list.get_children();width=p.followup_list.get_allocated_width()
        heights=[row.get_preferred_height_for_width(width)[1] for row in rows[:5]]
        actual=sum(row.get_allocated_height() for row in rows[:5])
        assert abs(p.followup_list_height-(sum(heights)+6))<=2,(p.followup_list_height,heights,width)
        assert p.followup_list_scroller.get_allocated_height()>=actual,(p.followup_list_scroller.get_allocated_height(),actual)
        return width,p.followup_list_height
    wide=check_fit()
    last=p.followup_list.get_children()[-1]
    last_bottom=pos(last,w)[1]+last.get_allocated_height()
    for viewport_name,viewport in (('follow-up tab',p.followup_tab_scroller),('editor pane',p.editor_scroller)):
        top=pos(viewport,w)[1]
        assert last_bottom<=top+viewport.get_allocated_height(),(viewport_name,last_bottom,top,viewport.get_allocated_height())
    w.resize(1120,820);pump(w,.7);narrow=check_fit()
    assert narrow[0]<wide[0],(wide,narrow)
    assert narrow[1]>=wide[1],(wide,narrow)
    for i in range(3):fq.add_followup(chat,text='Extra '+str(i))
    w._followups_changed();pump(w,.7);check_fit()
    assert p.followup_list_scroller.get_vscrollbar().get_visible()
    handle=p.followup_resize_handle
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    def expose_handle():
        adjustment=p.followup_tab_scroller.get_vadjustment()
        adjustment.set_value(pos(handle,p.followup_tab)[1]-80);pump(w)
        editor_adjustment=p.editor_scroller.get_vadjustment()
        editor_adjustment.set_value(pos(handle,p.editor_frame)[1]-120);pump(w)
        x,y=pos(handle,w)
        x+=handle.get_allocated_width()//2;y+=handle.get_allocated_height()//2
        for ancestor in (p.followup_tab_scroller,p.editor_scroller):
            ax,ay=pos(ancestor,w)
            assert ax<=x<ax+ancestor.get_allocated_width() and ay<=y<ay+ancestor.get_allocated_height(),(x,y,ax,ay,ancestor.get_allocated_height())
        origin=handle.get_window().get_origin()
        return origin[-2]+handle.get_allocated_width()//2,origin[-1]+handle.get_allocated_height()//2
    x,y=expose_handle()
    subprocess.run(['xdotool','mousemove',str(x),str(y)],check=True);pump(w)
    assert handle.get_state_flags() & Gtk.StateFlags.PRELIGHT
    subprocess.run(['xdotool','mousedown','1'],check=True);pump(w)
    subprocess.run(['xdotool','mousemove',str(x),str(y+50),'mouseup','1'],check=True);pump(w)
    assert p.followup_list_user_sized
    manual=p.followup_list_height
    w.resize(1440,1000);pump(w,.7)
    assert p.followup_list_height==manual
    x,y=expose_handle()
    subprocess.run(['xdotool','mousemove',str(x),str(y)],check=True);pump(w)
    assert handle.get_state_flags() & Gtk.StateFlags.PRELIGHT
    subprocess.run(['xdotool','click','--repeat','2','--delay','80','1'],check=True);pump(w,.7)
    assert not p.followup_list_user_sized
    check_fit()
finally:w.destroy()
''')


def test_followup_editor_pane_manual_position_survives_queue_refresh():
    run_gui(r'''
from recharge_ai_task import followup_queue as fq
chat=replace(a,title='Pane fit',send_prompt=True)
target_ui.discover_targets=lambda:Inventory([chat],providers=('codex',),installed_providers=('codex',))
w=make();p=w.recipient_panel
try:
    w.update_recipient(chat);w._apply_inventory(target_ui.discover_targets());pump(w)
    fq.add_followup(chat,text='First')
    p.select_recipient(chat.key);p.editor_tabs.set_current_page(1);w._followups_changed();pump(w,.7)
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    def pointer():
        window=p.split.get_handle_window();origin=window.get_origin()
        return origin[-2]+window.get_width()//2,origin[-1]+window.get_height()//2
    x,y=pointer();before=p.split.get_position()
    subprocess.run(['xdotool','mousemove',str(x),str(y),'mousedown','1'],check=True);pump(w)
    subprocess.run(['xdotool','mousemove',str(x),str(y+45),'mouseup','1'],check=True);pump(w)
    assert p._recipient_pane_user_sized
    manual=p.split.get_position();assert manual>before+10,(before,manual)
    fq.add_followup(chat,text='Second');w._followups_changed();pump(w,.7)
    assert p.split.get_position()==manual
    x,y=pointer();subprocess.run(['xdotool','mousemove',str(x),str(y),'click','--repeat','2','--delay','80','1'],check=True);pump(w,.7)
    assert not p._recipient_pane_user_sized
    assert p.split.get_position()!=manual
finally:w.destroy()
''')
