"""Isolated GTK3 GUI tests for the Quota Ping button, dialog, and Targets & actions group."""

import os
import subprocess
import sys

import pytest
from test_monitoring_status_ui import BOOT

pytestmark = pytest.mark.skipif(
    os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1",
    reason="Requires GTK display",
)


def run_ui(body):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            BOOT
            + r"""
from gi.repository import GLib
from recharge_ai_task import ping_delivery, ping_ui
from recharge_ai_task.model_options import ModelCatalog, ModelChoice, provider_model_spec
from recharge_ai_task.pings import (
    DEFAULT_MODE_COLORS,
    DEFAULT_PING_MESSAGE,
    PING_COLOR_PRESETS,
    PingConfig,
    PingStore,
    contrast_foreground,
    resolve_display_color,
)
ping_ui.discover_models = lambda provider, **kwargs: ModelCatalog(
    provider, provider_model_spec(provider).fallback_models, "static"
)
"""
            + body,
        ],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CRITICAL" not in result.stderr, result.stderr
    assert "Traceback" not in result.stderr, result.stderr


def test_new_ping_button_position_icon_tooltip_and_ctrl_p_shortcut():
    run_ui(
        r"""
w = make()
try:
    children = w.list_toolbar.get_children()
    chat_idx = children.index(w.new_chat_button)
    ping_idx = children.index(w.new_ping_button)
    spacer_idx = children.index(w.toolbar_spacer)
    assert ping_idx == chat_idx + 1 < spacer_idx, (chat_idx, ping_idx, spacer_idx)
    assert w.new_ping_button.get_label() == "New ping…"
    assert w.new_ping_button.get_image().get_icon_name()[0] == "alarm-symbolic"
    assert w.new_ping_button.get_always_show_image()
    assert "(Ctrl+P)" in w.new_ping_button.get_tooltip_text()

    # With 0 pings, ping group and Chats & targets header stay hidden.
    assert not w.recipient_panel.ping_group.get_visible()
    assert not w.recipient_panel.targets_group_header.get_visible()

    # Ctrl+P opens PingDialog via keyboard accelerator.
    w.set_accept_focus(True); w.set_focus_on_map(True); pump(w)
    xid = str(w.get_window().get_xid())
    subprocess.run(["xdotool", "windowactivate", "--sync", xid], check=True, timeout=5)
    subprocess.run(["xdotool", "key", "ctrl+p"], check=True, timeout=5)
    pump(w)
    d = getattr(w, "ping_dialog", None)
    assert d is not None and not d.closed
    assert d.get_transient_for() is w and d.get_modal()
    assert d.get_title() == "New quota ping"
    assert d.save_button.get_style_context().has_class("suggested-action")
    assert d.save_button.get_label() == "Create ping"
    assert not d.advanced_expander.get_expanded()

    # Escape closes dialog without saving anything.
    dxid = str(d.get_window().get_xid())
    subprocess.run(["xdotool", "windowactivate", "--sync", dxid], check=True, timeout=5)
    subprocess.run(["xdotool", "key", "Escape"], check=True, timeout=5)
    pump(w)
    assert d.closed
    assert PingStore().list_pings() == []
finally:
    w.destroy()
"""
    )


def test_target_provider_order_uses_target_and_ping_counts_and_keeps_filter():
    run_ui(
        r"""
from recharge_ai_task.targets import Target
store=PingStore()
for provider,count in (("codex",1),("claude",2),("gemini",3),("muse",2)):
    for index in range(count):
        store.save(PingConfig(id=f"{provider}-{index}",provider=provider,label=f"{provider} {index}"))
w=make();p=w.recipient_panel
try:
    claude_target=Target("session","claude-target","Claude target",provider="claude",
        send_prompt=True,send_goal=False)
    w.update_recipient(claude_target)
    p.refresh_pings()
    p.provider_filter.set_active_id("claude")
    p._update_provider_filter_counts()
    assert p.provider_filter.get_active_id()=="claude"
    assert p.provider_filter.order==[
        "all","codex","claude","gemini","muse","antigravity","opencode"]
    assert [child.get_child().provider_key for child in p.provider_filter.get_children()]==p.provider_filter.order
    assert p.provider_filter.buttons["all"].caption.get_text()=="All (11)"
    assert p.provider_filter.buttons["codex"].caption.get_text()=="Codex (3)"
    assert p.provider_filter.buttons["claude"].caption.get_text()=="Claude (3)"
    assert p.provider_filter.buttons["gemini"].caption.get_text()=="Gemini (3)"
    assert p.provider_filter.buttons["muse"].caption.get_text()=="Muse (2)"
finally:
    w.destroy()
"""
    )


def test_create_all_three_modes_provider_adaptations_and_persistence():
    run_ui(
        r"""
from datetime import date, timedelta
store = PingStore()
w = make(); p = w.recipient_panel
try:
    # Default provider follows active filter, else first installed or codex.
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    assert d.provider_combo.get_active_id() == "codex"
    assert d.delay_spin.get_value_as_int() == 15
    assert d.enabled_check.get_active()
    assert not d.skip_active_check.get_active()

    # 1) auto_weekly (codex)
    d.label_entry.set_text("Weekly Codex Anchor")
    d.delay_spin.set_value(30)
    assert d.auto_note.get_visible()
    assert "weekly quota window" in d.auto_note.get_text().lower()
    assert d.delay_row.get_visible() and not d.active_hours_box.get_visible() and not d.specific_box.get_visible()
    assert d.save_button.get_sensitive()
    d.response(Gtk.ResponseType.OK); pump(w)
    assert d.closed

    # 2) auto_5h with active hours (same provider: codex)
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    d.label_entry.set_text("Daytime 5h Roll")
    d.mode_buttons["auto_5h"].set_active(True); pump(w)
    assert d.active_hours_box.get_visible() and not d.active_hours_grid.get_sensitive()
    d.active_hours_check.set_active(True); pump(w)
    assert d.active_hours_grid.get_sensitive()
    d.active_start_hour.set_value(8); d.active_start_min.set_value(30)
    d.active_end_hour.set_value(22); d.active_end_min.set_value(15)
    assert d.active_start_hour.get_text() == "08"
    assert d.active_end_min.get_text() == "15"
    d.response(Gtk.ResponseType.OK); pump(w)

    # 3) specific_time weekly (same provider: codex)
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    d.label_entry.set_text("Morning Anchor")
    d.mode_buttons["specific_time"].set_active(True); pump(w)
    assert d.specific_box.get_visible() and not d.delay_row.get_visible()
    assert d.weekdays_box.get_visible() and not d.once_date_box.get_visible()
    assert not d.skip_active_check.get_active()
    d.weekday_buttons[0].set_active(True)
    d.weekday_buttons[2].set_active(True)
    d.time_hour_spin.set_value(9); d.time_min_spin.set_value(5)
    assert "Next ping:" in d.preview_label.get_text()
    # Unchecking all weekdays shows error and disables Save.
    for btn in d.weekday_buttons:
        btn.set_active(False)
    pump(w)
    assert not d.save_button.get_sensitive()
    assert d.preview_box.get_style_context().has_class("ping-preview-error")
    d.weekday_buttons[0].set_active(True); d.weekday_buttons[2].set_active(True); pump(w)
    assert d.save_button.get_sensitive()
    d.skip_active_check.set_active(True)
    d.response(Gtk.ResponseType.OK); pump(w)

    # 4) specific_time daily (gemini — interval fallback / no skip_if_active)
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    d.provider_combo.set_active_id("gemini"); pump(w)
    assert "Interval fallback (every 7 days)" in d.auto_note.get_text()
    d.mode_buttons["auto_5h"].set_active(True); pump(w)
    assert "Interval fallback (every 5 hours)" in d.auto_note.get_text()
    d.mode_buttons["specific_time"].set_active(True); pump(w)
    assert not d.skip_active_check.get_visible()
    d.repeat_combo.set_active_id("daily"); pump(w)
    assert not d.weekdays_box.get_visible() and not d.once_date_box.get_visible()
    d.label_entry.set_text("Gemini Daily")
    d.time_hour_spin.set_value(10); d.time_min_spin.set_value(0)
    d.response(Gtk.ResponseType.OK); pump(w)

    # 5) specific_time once + Antigravity quota group + advanced options
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    d.provider_combo.set_active_id("antigravity"); pump(w)
    assert d.quota_group_box.get_visible()
    d.quota_group_combo.set_active_id("Claude/GPT")
    d.mode_buttons["specific_time"].set_active(True)
    d.repeat_combo.set_active_id("once"); pump(w)
    assert d.once_date_box.get_visible()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    d.once_date_entry.set_text("not-a-date"); pump(w)
    assert not d.save_button.get_sensitive()
    d.once_date_entry.set_text(tomorrow); d.time_hour_spin.set_value(14); d.time_min_spin.set_value(30)
    d.advanced_expander.set_expanded(True)
    d.message_entry.set_text("ping!")
    d.label_entry.set_text("AGY Once")
    pump(w)
    assert d.save_button.get_sensitive()
    d.response(Gtk.ResponseType.OK); pump(w)

    # Verify persistence and group placement inside RecipientPanel.
    saved = store.list_pings()
    assert len(saved) == 5, saved
    by_label = {x.label: x for x in saved}
    assert by_label["Weekly Codex Anchor"].mode == "auto_weekly"
    assert by_label["Weekly Codex Anchor"].delay_seconds == 30
    roll = by_label["Daytime 5h Roll"]
    assert roll.mode == "auto_5h" and roll.active_hours_enabled
    assert roll.active_start == "08:30" and roll.active_end == "22:15"
    anchor = by_label["Morning Anchor"]
    assert anchor.mode == "specific_time" and anchor.schedule_kind == "weekly"
    assert anchor.weekdays == (0, 2) and anchor.time_of_day == "09:05" and anchor.skip_if_active
    assert by_label["Gemini Daily"].schedule_kind == "daily"
    once = by_label["AGY Once"]
    assert once.provider == "antigravity" and once.quota_group == "Claude/GPT"
    assert once.once_at == f"{tomorrow} 14:30" and once.message == "ping!"

    # Verify layout order inside list_container:
    # targets_group_header -> list -> ping_group -> empty_label
    container_children = p.list_container.get_children()
    assert container_children.index(p.targets_group_header) < container_children.index(p.list) < container_children.index(p.ping_group)
    assert p.targets_group_header.get_visible()
    assert p.ping_group.get_visible()
    assert not p.empty_label.get_visible()
    assert len(p.ping_group.rows) == 5
    # Verify existing target rows are untouched.
    assert set(p.rows) == {a.key, b.key}
    assert pos(p.targets_group_header, p.list_container)[1] < pos(p.list, p.list_container)[1] < pos(p.ping_group, p.list_container)[1]
    assert "5 on" in p.ping_group.count_label.get_text()
finally:
    w.destroy()
"""
    )


def test_color_presets_custom_hex_and_dark_light_contrast():
    run_ui(
        r"""
def rel_lum(hex_color):
    vals = []
    for i in (1, 3, 5):
        c = int(hex_color[i:i+2], 16) / 255.0
        vals.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]

def contrast(c1, c2):
    l1, l2 = sorted((rel_lum(c1), rel_lum(c2)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)

w = make(); p = w.recipient_panel
try:
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    # Before user customizes color, switching mode updates default color.
    assert d._selected_color == DEFAULT_MODE_COLORS["auto_weekly"]
    d.mode_buttons["auto_5h"].set_active(True); pump(w)
    assert d._selected_color == DEFAULT_MODE_COLORS["auto_5h"]
    d.mode_buttons["specific_time"].set_active(True); pump(w)
    assert d._selected_color == DEFAULT_MODE_COLORS["specific_time"]

    # Clicking a preset swatch marks customized and shows checkmark.
    coral_hex = dict((pid, lh) for pid, _name, lh, _dh in PING_COLOR_PRESETS)["coral"]
    d.swatch_buttons[coral_hex].clicked(); pump(w)
    assert d.swatch_buttons[coral_hex].get_label() == "✓"
    assert d.swatch_buttons[coral_hex].get_style_context().has_class("ping-swatch-active")
    # Switching mode now preserves user's chosen color.
    d.mode_buttons["auto_weekly"].set_active(True); pump(w)
    assert d._selected_color == coral_hex

    # Custom color button syncs bidirectionally.
    custom = rgba("#0d47a1")
    d.color_button.set_rgba(custom)
    d.color_button.emit("color-set"); pump(w)
    assert d._selected_color == "#0d47a1"
    assert "#0d47a1" in d.color_hex_label.get_text()
    assert all(btn.get_label().strip() == "" for btn in d.swatch_buttons.values())
    d.label_entry.set_text("Custom Dark Blue")
    d.response(Gtk.ResponseType.OK); pump(w)

    # Create a second ping using a preset swatch.
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    teal_hex = dict((pid, lh) for pid, _name, lh, _dh in PING_COLOR_PRESETS)["teal"]
    d.swatch_buttons[teal_hex].clicked(); pump(w)
    d.label_entry.set_text("Teal Preset")
    d.response(Gtk.ResponseType.OK); pump(w)

    for dark in (False, True):
        Gtk.Settings.get_default().set_property("gtk-theme-name", "Adwaita")
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", dark)
        pump(w)
        p.ping_group._rebuild_css()
        for row in p.ping_group.rows.values():
            disp = resolve_display_color(row.ping.effective_color(), dark=dark)
            fg = contrast_foreground(disp)
            assert fg in ("#ffffff", "#111111")
            ratio = contrast(disp, fg)
            assert ratio >= 4.5, (dark, disp, fg, ratio)
            assert row._stripe_color == disp
            # Verify badge widget resolves non-transparent contrasting colors.
            bctx = row.schedule_badge.get_style_context()
            bfg = bctx.get_color(row.schedule_badge.get_state_flags())
            assert bfg.alpha > 0.5
finally:
    w.destroy()
"""
    )


def test_toggle_bulk_edit_delete_and_ping_now_actions():
    run_ui(
        r"""
import threading
store = PingStore()
ping_calls = []
done_event = threading.Event()

def fake_send_ping(ping, *args, **kwargs):
    ping_calls.append((ping.id, kwargs.get("source")))
    done_event.set()
    return ping_delivery.PingResult(ok=True, status="started", detail="Quota timer active", timer_started=True, quota_resets_at=int(time.time()) + 3600)

# Force local fallback by simulating tray unreachable for ping_now.
orig_control = target_ui.tray_control.request
def control_no_ping_now(command="status", **kw):
    if command == "ping_now":
        raise ConnectionRefusedError("tray offline")
    return orig_control(command, **kw)
target_ui.tray_control.request = control_no_ping_now
ping_delivery.send_ping = fake_send_ping

p1 = store.save(PingConfig(id="p1", provider="codex", label="Alpha", mode="auto_weekly", enabled=True))
p2 = store.save(PingConfig(id="p2", provider="codex", label="Beta", mode="auto_5h", enabled=True))

w = make(); panel = w.recipient_panel; group = panel.ping_group
try:
    assert set(group.rows) == {"p1", "p2"}
    assert group.bulk_toggle_button.get_visible()
    assert group.bulk_toggle_button.get_label() == "Pause all"
    assert "2 on" in group.count_label.get_text()

    # Segmented On / Pause toggle on p1.
    row1 = group.rows["p1"]
    assert row1.on_button.get_active() and not row1.pause_button.get_active()
    assert "● On" in row1.state_pill.get_text()
    row1.pause_button.set_active(True); pump(w)
    assert not store.get("p1").enabled
    assert row1.get_style_context().has_class("ping-row-paused")
    assert "⏸ Paused" in row1.state_pill.get_text()
    assert "1 on · 1 paused" in group.count_label.get_text()

    # Bulk Pause all -> all paused -> button flips to Resume all.
    group.bulk_toggle_button.clicked(); pump(w)
    assert all(not p.enabled for p in store.list_pings())
    assert group.bulk_toggle_button.get_label() == "Resume all"
    assert "2 paused" in group.count_label.get_text()

    # Bulk Resume all -> all on.
    group.bulk_toggle_button.clicked(); pump(w)
    assert all(p.enabled for p in store.list_pings())
    assert group.bulk_toggle_button.get_label() == "Pause all"

    # Edit updates an existing ping.
    group.rows["p1"].edit_button.clicked(); pump(w)
    d = w.ping_dialog
    assert d.editing and d.get_title() == "Edit quota ping"
    assert d.save_button.get_label() == "Save ping"
    d.label_entry.set_text("Alpha Edited")
    d.delay_spin.set_value(45)
    # Left/Right arrow navigation between Cancel and Save ping.
    d.cancel.grab_focus(); pump(w)
    dxid = str(d.get_window().get_xid())
    subprocess.run(["xdotool", "windowactivate", "--sync", dxid], check=True, timeout=5)
    subprocess.run(["xdotool", "key", "Right"], check=True, timeout=5); pump(w)
    assert d.save_button.has_focus()
    subprocess.run(["xdotool", "key", "Left"], check=True, timeout=5); pump(w)
    assert d.cancel.has_focus()
    d.response(Gtk.ResponseType.OK); pump(w)
    assert store.get("p1").label == "Alpha Edited"
    assert store.get("p1").delay_seconds == 45
    assert "Alpha Edited" in group.rows["p1"].title_label.get_text()

    # Ping now via local fallback invokes send_ping and records status.
    group.rows["p1"].ping_now_button.clicked()
    assert done_event.wait(timeout=3)
    pump(w, .35)
    assert ping_calls == [("p1", "manual")]
    updated = store.get("p1")
    assert updated.last_status == "started" and updated.ping_count == 1
    assert "Next in" in group.rows["p1"].status_label.get_text()

    # 1-second render_quota countdown tick must not write to pings.sqlite.
    before_mtime = store.path.stat().st_mtime_ns
    w.render_quota(); pump(w, .05)
    assert store.path.stat().st_mtime_ns == before_mtime

    # Delete without confirmation removes ping immediately.
    assert group.delete_ping("p2", confirm=False)
    assert store.get("p2") is None
    assert len(group.rows) == 1
    assert not group.bulk_toggle_button.get_visible()

    # Confirmed delete dialog test via real ConfirmDeleteDialog + Delete/Cancel buttons.
    confirm_dlg = ping_ui.ConfirmDeleteDialog(w, store.get("p1"))
    confirm_dlg.show_all(); pump(w)
    assert confirm_dlg.get_focus() is confirm_dlg.cancel_button
    cxid = str(confirm_dlg.get_window().get_xid())
    subprocess.run(["xdotool", "windowactivate", "--sync", cxid], check=True, timeout=5)
    subprocess.run(["xdotool", "key", "Right"], check=True, timeout=5); pump(w)
    assert confirm_dlg.delete_button.has_focus()
    subprocess.run(["xdotool", "key", "Left"], check=True, timeout=5); pump(w)
    assert confirm_dlg.cancel_button.has_focus()
    confirm_dlg.destroy()

    # Confirmed delete via group.delete_ping(confirm=True) using GLib idle response.
    def _answer_delete(response):
        def _cb():
            for win in Gtk.Window.list_toplevels():
                if isinstance(win, ping_ui.ConfirmDeleteDialog):
                    win.response(response)
                    return False
            return True
        GLib.timeout_add(80, _cb)

    _answer_delete(Gtk.ResponseType.CANCEL)
    assert not group.delete_ping("p1", confirm=True)
    assert store.get("p1") is not None
    _answer_delete(Gtk.ResponseType.OK)
    assert group.delete_ping("p1", confirm=True)
    assert store.get("p1") is None

    # Shift+Click on delete button skips confirmation.
    p3 = store.save(PingConfig(id="p3", provider="codex", label="Gamma", mode="auto_weekly", enabled=True))
    panel.refresh_pings(); pump(w)
    del_btn = group.rows["p3"].delete_button
    w.set_accept_focus(True); w.set_focus_on_map(True); pump(w)
    xid = str(w.get_window().get_xid())
    subprocess.run(["xdotool", "windowactivate", "--sync", xid], check=True, timeout=5)
    pump(w)
    va = panel.list_scroller.get_vadjustment()
    va.set_value(max(0.0, va.get_upper() - va.get_page_size()))
    pump(w)
    x, y = pos(del_btn, w)
    sy = panel.list_scroller.translate_coordinates(w, 0, 0)[1]
    sh = panel.list_scroller.get_allocated_height()
    assert sy <= y and y + del_btn.get_allocated_height() <= sy + sh, (sy, sh, y, del_btn.get_allocated_height(), va.get_value(), va.get_upper(), va.get_page_size())
    subprocess.run(["xdotool", "mousemove", "--window", xid, "10", "10"], check=True, timeout=5)
    pump(w, .05)
    subprocess.run(
        ["xdotool", "mousemove", "--window", xid, str(x + del_btn.get_allocated_width() // 2),
         str(y + del_btn.get_allocated_height() // 2)],
        check=True, timeout=5,
    )
    pump(w, .05)
    subprocess.run(["xdotool", "keydown", "Shift_L", "click", "1", "keyup", "Shift_L"], check=True, timeout=5)
    pump(w)
    assert store.get("p3") is None, (x, y, sy, sh, del_btn.get_allocation().width, del_btn.get_allocation().height)
finally:
    w.destroy()
"""
    )


def test_provider_filter_and_empty_label_with_ping_only_provider():
    run_ui(
        r"""
store = PingStore()
store.save(PingConfig(id="cx1", provider="codex", label="Codex Weekly", mode="auto_weekly"))
store.save(PingConfig(id="gm1", provider="gemini", label="Gemini Daily", mode="specific_time", schedule_kind="daily", time_of_day="09:00"))

w = make(); p = w.recipient_panel; group = p.ping_group
try:
    # All filter: both chats and both pings visible.
    assert len(p._visible_rows()) == 2
    assert [x.id for x in group.visible_pings()] == ["cx1", "gm1"]
    assert p.targets_group_header.get_visible()
    assert group.get_visible()
    assert not p.empty_label.get_visible()
    # Gemini provider filter button is visible because it has a ping.
    assert p.provider_filter.buttons["gemini"].get_parent().get_visible()

    # Filter to Gemini (0 chat targets, 1 ping): empty_label stays HIDDEN.
    click(p.provider_filter.buttons["gemini"], w)
    assert len(p._visible_rows()) == 0
    assert [x.id for x in group.visible_pings()] == ["gm1"]
    assert p.targets_group_header.get_visible()
    assert group.get_visible()
    assert not p.empty_label.get_visible()

    # Filter to Codex (2 chat targets, 1 ping): only Codex ping shown.
    click(p.provider_filter.buttons["codex"], w)
    assert len(p._visible_rows()) == 2
    assert [x.id for x in group.visible_pings()] == ["cx1"]
    assert group.get_visible()
    assert not p.empty_label.get_visible()

    # Delete Codex ping while filtered to Codex -> header and group hide, chats remain.
    assert group.delete_ping("cx1", confirm=False)
    pump(w)
    assert not group.get_visible()
    assert not p.targets_group_header.get_visible()
    assert not p.empty_label.get_visible()

    # Also test main provider filter sets default provider for new_ping.
    click(w.provider_filter.buttons["all"], w)
    click(p.provider_filter.buttons["gemini"], w)
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    assert d.provider_combo.get_active_id() == "gemini"
    d.destroy()
finally:
    w.destroy()
"""
    )


def test_narrow_width_fit_for_dialog_and_recipient_panel():
    run_ui(
        r"""
store = PingStore()
store.save(PingConfig(id="p1", provider="codex", label="Very long quota ping name for narrow pane check", mode="auto_weekly"))
store.save(PingConfig(id="p2", provider="claude", label="Second ping", mode="specific_time", schedule_kind="weekly", weekdays=(0, 2, 4), time_of_day="08:00"))

w = make(); p = w.recipient_panel; group = p.ping_group
try:
    # Shrink dialog to 480px width.
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    d.mode_buttons["specific_time"].set_active(True); pump(w)
    d.resize(480, 420); pump(w)
    assert d.get_size().width <= 480 and d.get_size().height <= 420, d.get_size()
    assert d.save_button.get_visible() and d.save_button.get_allocation().height > 0
    assert d.cancel.get_visible() and d.cancel.get_allocation().height > 0
    assert d.scroller.get_vadjustment().get_upper() > 0
    d.destroy()

    # Shrink main window & recipient list panel down toward minimum width (>=250px).
    w.resize(980, 720); pump(w)
    w.recipient_panel.split.set_position(250); pump(w)
    list_w = p.list_scroller.get_allocated_width()
    assert list_w >= 250, list_w
    for row in group.rows.values():
        assert row.get_visible()
        for btn in (row.on_button, row.pause_button, row.ping_now_button, row.edit_button, row.delete_button):
            bx, _by = pos(btn, row)
            assert bx >= 0 and bx + btn.get_allocated_width() <= row.get_allocated_width() + 2, (
                list_w, row.get_allocated_width(), bx, btn.get_allocated_width()
            )
finally:
    w.destroy()
"""
    )


def test_ping_now_uses_tray_when_available_without_local_fallback():
    run_ui(
        r"""
import threading
store = PingStore()
store.save(PingConfig(id="p-tray", provider="codex", label="Tray Ping", mode="auto_weekly", enabled=True))
tray_ping_calls = []
tray_called = threading.Event()
local_calls = []
orig_control = target_ui.tray_control.request

def control_with_ping_now(command="status", **kw):
    if command == "ping_now":
        tray_ping_calls.append((command, kw.get("ping_id")))
        tray_called.set()
        return {"ok": True, "started": True, "ping_id": kw.get("ping_id")}
    return orig_control(command, **kw)

def fail_local_send(*args, **kwargs):
    local_calls.append((args, kwargs))
    raise AssertionError("Local send_ping fallback must not run when tray handles ping_now")

target_ui.tray_control.request = control_with_ping_now
ping_delivery.send_ping = fail_local_send

w = make(); group = w.recipient_panel.ping_group
try:
    group.rows["p-tray"].ping_now_button.clicked()
    assert tray_called.wait(timeout=3)
    pump(w, .3)
    assert tray_ping_calls == [("ping_now", "p-tray")], tray_ping_calls
    assert local_calls == [], local_calls
finally:
    w.destroy()
"""
    )


def test_antigravity_both_pools_creates_two_separate_pings_and_disambiguates_labels():
    run_ui(
        r"""
store = PingStore()
agy_models = (
    ModelChoice("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
    ModelChoice("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
    ModelChoice("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ModelChoice("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
)
ping_ui.discover_models = lambda provider, **kwargs: (
    ModelCatalog("antigravity", agy_models, "live")
    if provider == "antigravity"
    else ModelCatalog(provider, provider_model_spec(provider).fallback_models, "static")
)

w = make(); group = w.recipient_panel.ping_group
try:
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    d.provider_combo.set_active_id("antigravity"); pump(w, .1)
    assert d.quota_group_combo.get_active_id() == ping_ui.ANTIGRAVITY_BOTH_GROUPS
    assert not d.model_combo.get_sensitive()
    note = d.model_note.get_text()
    assert "gemini-4-hydrogen-low" in note and "claude-sonnet-5-5-low" in note, note
    assert "Creates 2 separate pings" in d.preview_label.get_text()
    d.response(Gtk.ResponseType.OK); pump(w)

    saved = store.list_pings()
    assert len(saved) == 2
    assert [(p.quota_group, p.model, p.label) for p in saved] == [
        ("Gemini", "", ""),
        ("Claude/GPT", "", ""),
    ]
    assert len(d.saved_pings) == 2

    # Custom label is disambiguated across the two created pings.
    w.new_ping_button.clicked(); d2 = w.ping_dialog; pump(w)
    d2.provider_combo.set_active_id("antigravity"); pump(w, .1)
    d2.label_entry.set_text("Weekly AGY"); pump(w)
    d2.response(Gtk.ResponseType.OK); pump(w)

    all_saved = store.list_pings()
    assert len(all_saved) == 4
    assert [(p.quota_group, p.label) for p in all_saved[2:]] == [
        ("Gemini", "Weekly AGY (Gemini)"),
        ("Claude/GPT", "Weekly AGY (Claude/GPT)"),
    ]
    assert len(group.rows) == 4
finally:
    w.destroy()
"""
    )


def test_antigravity_single_pool_filters_models_and_rejects_cross_pool_override():
    run_ui(
        r"""
discover_calls = []
agy_models = (
    ModelChoice("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
    ModelChoice("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
    ModelChoice("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ModelChoice("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
)
def fake_discover(provider, **kwargs):
    discover_calls.append(provider)
    if provider == "antigravity":
        return ModelCatalog("antigravity", agy_models, "live")
    return ModelCatalog(provider, provider_model_spec(provider).fallback_models, "static")

ping_ui.discover_models = fake_discover

w = make()
try:
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w)
    d.provider_combo.set_active_id("antigravity"); pump(w, .1)
    agy_discover_count = discover_calls.count("antigravity")
    assert agy_discover_count == 1

    d.quota_group_combo.set_active_id("Gemini"); pump(w)
    assert d.model_combo.get_sensitive()
    assert set(d._model_choices) == {"gemini-helium-xhigh", "gemini-4-hydrogen-low"}
    assert "Auto cheapest model for Gemini: gemini-4-hydrogen-low." in d.model_note.get_text()

    d.quota_group_combo.set_active_id("Claude/GPT"); pump(w)
    assert set(d._model_choices) == {"claude-opus-5-5-high", "claude-sonnet-5-5-low"}
    assert "Auto cheapest model for Claude/GPT: claude-sonnet-5-5-low." in d.model_note.get_text()
    # Switching quota pools filters in memory without re-running discovery.
    assert discover_calls.count("antigravity") == agy_discover_count

    # Entering a Gemini model while Claude/GPT is selected fails validation.
    d.model_combo.get_child().set_text("gemini-4-hydrogen-low"); pump(w)
    assert not d.save_button.get_sensitive()
    assert d.preview_box.get_style_context().has_class("ping-preview-error")
    assert "Gemini quota pool" in d.preview_label.get_text()

    # Switching back to a matching model re-enables Save.
    d.model_combo.get_child().set_text("claude-sonnet-5-5-low"); pump(w)
    assert d.save_button.get_sensitive()
    d.destroy()
finally:
    w.destroy()
"""
    )


def test_antigravity_edit_hides_both_and_updates_single_ping():
    run_ui(
        r"""
store = PingStore()
existing = store.save(PingConfig(id="ag-edit", provider="antigravity", mode="auto_weekly", quota_group="Gemini", label="Pool Ping"))
w = make(); group = w.recipient_panel.ping_group
try:
    group.rows["ag-edit"].edit_button.clicked(); pump(w)
    d = w.ping_dialog
    assert d.editing
    assert d.quota_group_combo.get_active_id() == "Gemini"
    # "both" must not be offered when editing an existing ping.
    ids = []
    model = d.quota_group_combo.get_model()
    it = model.get_iter_first()
    while it is not None:
        ids.append(model.get_value(it, 1))
        it = model.iter_next(it)
    assert ping_ui.ANTIGRAVITY_BOTH_GROUPS not in ids
    assert d.model_combo.get_sensitive()

    d.label_entry.set_text("Pool Ping Updated"); pump(w)
    d.response(Gtk.ResponseType.OK); pump(w)
    rows = store.list_pings()
    assert len(rows) == 1
    assert rows[0].id == "ag-edit" and rows[0].quota_group == "Gemini" and rows[0].label == "Pool Ping Updated"
finally:
    w.destroy()
"""
    )


def test_ping_row_displays_antigravity_quota_pool_and_tooltip_defaults():
    run_ui(
        r"""
store = PingStore()
store.save(PingConfig(id="u", provider="antigravity", mode="auto_weekly", quota_group="Gemini"))
store.save(PingConfig(id="c", provider="antigravity", mode="auto_5h", quota_group="Claude/GPT", label="Anchor"))
store.save(PingConfig(id="d", provider="antigravity", mode="auto_weekly", quota_group="Gemini", label="My Gemini rule"))
store.save(PingConfig(id="cl", provider="claude", mode="auto_weekly", label="Claude Weekly"))

w = make(); group = w.recipient_panel.ping_group
try:
    assert "Antigravity (Gemini)" in group.rows["u"].title_label.get_text()
    assert group.rows["c"].title_label.get_text() == "Antigravity (Claude/GPT) · Anchor"
    assert group.rows["d"].title_label.get_text() == "Antigravity · My Gemini rule"

    tip_u = group.rows["u"].get_tooltip_text()
    assert "Quota pool: Gemini" in tip_u and "Model: Auto cheapest" in tip_u
    tip_cl = group.rows["cl"].get_tooltip_text()
    assert "Model: Auto cheapest (haiku)" in tip_cl
finally:
    w.destroy()
"""
    )


def test_dialog_auto_cheapest_hints_for_claude_and_codex():
    run_ui(
        r"""
def fake_discover(provider, **kwargs):
    if provider == "codex":
        return ModelCatalog(
            "codex",
            (
                ModelChoice("gpt-6.1-terra", "GPT-6.1 Terra (default)", ("medium", "high"), "medium"),
                ModelChoice("gpt-6-luna", "GPT-6 Luna", ("low", "medium"), "medium"),
            ),
            "live",
        )
    return ModelCatalog(provider, provider_model_spec(provider).fallback_models, "static")

ping_ui.discover_models = fake_discover

w = make()
try:
    w.new_ping_button.clicked(); d = w.ping_dialog; pump(w, .1)
    assert d.provider_combo.get_active_id() == "codex"
    assert "Auto cheapest model: gpt-6-luna." in d.model_note.get_text()

    d.provider_combo.set_active_id("claude"); pump(w, .1)
    assert "Auto cheapest model: haiku" in d.model_note.get_text()
    d.destroy()
finally:
    w.destroy()
"""
    )


def test_quota_ping_rows_do_not_select_or_activate():
    run_ui(r'''
store=PingStore()
for key in ('first','second'):
    store.save(PingConfig(id=key,provider='codex',label=key))
w=make();panel=w.recipient_panel;group=panel.ping_group
try:
    panel.select_recipient(a.key);pump(w)
    selected_before=set(panel.selected_keys)
    targets_before=dict(w.selected)
    calls=[]
    group.edit_ping=lambda *args,**kwargs:calls.append(('edit',args))
    group.delete_ping=lambda *args,**kwargs:calls.append(('delete',args))
    group.ping_now=lambda *args,**kwargs:calls.append(('ping',args))
    row=group.rows['first'];other=group.rows['second']
    adjustment=w.recipient_panel.list_scroller.get_vadjustment()
    adjustment.set_value(adjustment.get_upper()-adjustment.get_page_size());pump(w)
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True,timeout=5)
    click(row.title_label,w)
    x,y=pos(row.title_label,w)
    subprocess.run(['xdotool','mousemove','--window',xid,str(x+10),str(y+10),'click','--repeat','2','--delay','80','1'],check=True,timeout=5);pump(w)
    subprocess.run(['xdotool','key','ctrl+a'],check=True,timeout=5);pump(w)
    subprocess.run(['xdotool','keydown','shift'],check=True,timeout=5)
    click(other.title_label,w)
    subprocess.run(['xdotool','keyup','shift'],check=True,timeout=5);pump(w)
    w.set_focus(None);pump(w)
    for key in ('space','Return','Delete'):
        subprocess.run(['xdotool','key',key],check=True,timeout=5);pump(w)
    assert group.ping_list.get_selection_mode()==Gtk.SelectionMode.NONE
    assert group.ping_list.get_selected_rows()==[]
    for item in (row,other):
        assert not item.get_selectable() and not item.get_can_focus() and not item.get_activatable()
        assert not item.is_selected() and not item.get_state_flags() & Gtk.StateFlags.SELECTED
    assert all(p.enabled for p in store.list_pings())
    assert calls==[]
    row.on_button.grab_focus();pump(w)
    subprocess.run(['xdotool','key','Tab'],check=True,timeout=5);pump(w)
    assert w.get_focus() is row.pause_button
    subprocess.run(['xdotool','key','Delete'],check=True,timeout=5);pump(w)
    assert store.get('first').enabled and calls==[]
    subprocess.run(['xdotool','key','space'],check=True,timeout=5);pump(w)
    assert not store.get('first').enabled
    assert calls==[]
    row.edit_button.grab_focus();pump(w)
    subprocess.run(['xdotool','key','Return'],check=True,timeout=5);pump(w)
    assert calls==[('edit',('first',))]
    assert panel.selected_keys==selected_before and w.selected==targets_before
finally:w.destroy()
''')


def test_quota_ping_header_collapses_and_restores_list_with_pointer_and_keyboard():
    run_ui(r'''
store=PingStore()
for key in ('collapse-a','collapse-b'):
    store.save(PingConfig(id=key,provider='codex',label=key))
ping_delivery.send_ping=lambda *args,**kwargs:(_ for _ in ()).throw(AssertionError('Collapse sent a ping'))
w=make();panel=w.recipient_panel;group=panel.ping_group
try:
    def reveal_header():
        adjustment=panel.list_scroller.get_vadjustment()
        adjustment.set_value(pos(group.header_bar,panel.list_container)[1]);pump(w)
    reveal_header()
    initial_height=group.get_allocated_height()
    assert group.expanded and group.list_revealer.get_child_revealed()
    assert 'Collapse' in group.header_toggle_button.get_tooltip_text()
    click(group.header_title,w);pump(w,.3)
    assert not group.expanded and not group.list_revealer.get_child_revealed()
    assert group.get_allocated_height()<initial_height-30
    assert group.header_disclosure.get_icon_name()[0]=='pan-end-symbolic'
    assert group.header_toggle_button.get_accessible().get_name()=='Expand quota pings'
    assert all(p.enabled and p.ping_count==0 for p in store.list_pings())
    group.refresh();group.update_countdowns();pump(w)
    assert not group.expanded
    # Header toolbar actions do not expand the list or invoke inference.
    click(group.bulk_toggle_button,w)
    assert not group.expanded and all(not p.enabled for p in store.list_pings())
    new_calls=[];group.on_new=lambda:new_calls.append(True)
    click(group.add_button,w)
    assert new_calls==[True] and not group.expanded
    # Both ordinary button activation keys toggle the header.
    group.header_toggle_button.grab_focus();pump(w)
    subprocess.run(['xdotool','key','space'],check=True,timeout=5);pump(w,.3)
    assert group.expanded and group.list_revealer.get_child_revealed()
    assert group.get_allocated_height()>=initial_height-4
    subprocess.run(['xdotool','key','Return'],check=True,timeout=5);pump(w,.3)
    assert not group.expanded
    w.check_resize();surface=cairo.ImageSurface(cairo.FORMAT_ARGB32,*w.get_size());w.draw(cairo.Context(surface))
    surface.write_to_png('/tmp/2026-12-26_quota-pings-collapsed.png')
    reveal_header();click(group.header_title,w);pump(w,.3)
    assert group.expanded and group.list_revealer.get_child_revealed()
finally:w.destroy()
''')


def test_ping_toggle_and_delete_hover_feedback_in_light_and_dark():
    run_ui(r'''
store=PingStore();store.save(PingConfig(id='hover',provider='codex',label='Hover feedback'))
w=make();group=w.recipient_panel.ping_group
try:
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True,timeout=5)
    def move_to(button):
        x,y=pos(button,w)
        subprocess.run(['xdotool','mousemove','--window',xid,str(x+button.get_allocated_width()//2),str(y+button.get_allocated_height()//2)],check=True)
        pump(w,.2)
    def leave():
        subprocess.run(['xdotool','mousemove','0','0'],check=True);pump(w,.2)
    def background(button):
        context=button.get_style_context()
        return context.get_background_color(context.get_state())
    for dark in (False,True):
        Gtk.Settings.get_default().set_property('gtk-theme-name','Adwaita')
        Gtk.Settings.get_default().set_property('gtk-application-prefer-dark-theme',dark);pump(w)
        group._rebuild_css();pump(w)
        for enabled in (True,False):
            row=group.rows['hover']
            (row.on_button if enabled else row.pause_button).clicked();pump(w)
            adjustment=w.recipient_panel.list_scroller.get_vadjustment()
            adjustment.set_value(adjustment.get_upper()-adjustment.get_page_size());pump(w)
            for button in (row.on_button,row.pause_button,row.delete_button):
                leave();before=background(button)
                move_to(button);after=background(button)
                assert button.get_state_flags() & Gtk.StateFlags.PRELIGHT
                assert max(abs(getattr(before,key)-getattr(after,key)) for key in ('red','green','blue','alpha'))>.08,(dark,enabled,button.get_accessible().get_name(),before,after)
                if button is row.delete_button:
                    assert after.red>after.green+.12 and after.red>after.blue+.12,after
                assert store.get('hover').enabled==enabled and store.get('hover').ping_count==0
    leave()
finally:w.destroy()
''')


def test_quota_ping_row_tooltip_omits_color_and_row_shortcuts():
    run_ui(r'''
store=PingStore()
store.save(PingConfig(id='tooltip',provider='codex',label='Tooltip'))
w=make();row=w.recipient_panel.ping_group.rows['tooltip']
try:
    tip=row.get_tooltip_text()
    assert 'Provider:' in tip and 'Schedule:' in tip
    assert 'Color:' not in tip and 'double-click' not in tip
    assert 'Space:' not in tip and 'Enter /' not in tip and 'Delete:' not in tip
    assert row.status_label.get_tooltip_text()==tip
finally:w.destroy()
''')
