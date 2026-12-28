"""Editable target plans, effective messages and continuation allowances."""
from collections import Counter
from dataclasses import replace
from uuid import uuid4
from gi.repository import Gdk, GLib, Gtk, Pango

from .provider_ui import ProviderButtons, PROVIDER_NAMES
from .wrapping_button import WrappingButton
from .transfer_arrow import TransferButton
from .config import AppConfig
from .resizable_editor import ResizableEditor
from .delivery_policy import Usage, UsageLedger, effective_limit, effective_message
from .recipient_readiness import recipient_readiness
from .recipient_readiness import target_health
from .status_display import status_colors, DARK_COLORS
from .status_display import draw_target_border
from .project_context import target_caption, context_detail
from .ping_ui import PingGroupSection
from .followup_queue import (
    STOP_TRACKING_STATUSES,
    add_followup,
    clear_finished,
    delete_followup,
    get_followup,
    list_followups,
    move_followup,
    provider_queue_capability,
    push_codex_native_queue,
    requeue_followup,
    stop_tracking_followup,
    update_followup,
)
from .followup_ui_helpers import (
    StopTrackingDialog,
    build_followup_item_row,
    clamp_followup_list_height,
    followup_banner_content,
    followup_composer_options,
    followup_feedback_markup,
    followup_outcome_level,
    followup_row_strip_content,
    followup_status_badge,
    followup_tab_summary,
    new_chat_model_summary as _new_chat_model_summary,
    stop_tracking_feedback_message,
)
from .storage.revisions import RevisionTracker
from .ui_worker import StorageWorker, load_recipient_cache_bundle


class ActionFlowBoxChild(Gtk.FlowBoxChild):
    """Request height for the width GTK actually assigns to the action."""
    def do_get_preferred_height_for_width(self, width):
        button = self.get_child()
        allocated = button.get_allocated_width()
        return button.get_preferred_height_for_width(allocated if allocated > 1 else width)

    def do_get_preferred_height(self):
        return self.do_get_preferred_height_for_width(self.get_allocated_width())


class LimitControl(Gtk.Box):
    def __init__(self, changed, *, inherit=False, off=False):
        super().__init__(spacing=4)
        self.updating = False
        if off:
            self.get_style_context().add_class("action-limit")
        self.inherit = inherit
        self.number_before_edit = None
        self.number = Gtk.SpinButton.new_with_range(0, 1000000, 1)
        self.number.set_value(1)
        self.number.set_tooltip_text("Maximum actions since the last count reset. A limit of 0 disables the action (Enter to save, Esc to cancel, Up / Down to step)")
        self.number.set_width_chars(4)
        self.unlimited = Gtk.ToggleButton(label="∞")
        self.limited = Gtk.ToggleButton(label="1")
        self.unlimited.get_accessible().set_name("Unlimited")
        self._size_infinity(self.unlimited)
        self.unlimited.set_tooltip_text("Use an unlimited allowance for this target (Enter / Space)")
        self.limited.set_tooltip_text("Select the displayed fixed allowance. Activate it again to edit (Enter / Space)")
        self.last_value = None
        self.modes = {}
        if off:
            self.off = Gtk.ToggleButton(label="Off")
            self.off.get_style_context().add_class("action-off")
            self.off.set_tooltip_text("Do not send this action to this target (Enter / Space)")
            self.modes["off"] = self.off
        if inherit:
            self.default = Gtk.ToggleButton(label="Global default")
            self.default.set_tooltip_text("Inherit the global limit, including future changes (Enter / Space)")
            self.modes["default"] = self.default
        self.modes.update(unlimited=self.unlimited, limited=self.limited)
        linked = Gtk.Box()
        linked.get_style_context().add_class("linked")
        for kind, button in self.modes.items():
            linked.pack_start(button, False, False, 0)
            button.connect("clicked", lambda _button, key=kind: self._mode(key, changed))
        self.pack_start(linked, False, False, 0)
        self.number_popover = Gtk.Popover.new(self.limited)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=8)
        content.pack_start(Gtk.Label(label="Maximum actions per target:"), False, False, 0)
        content.pack_start(self.number, False, False, 0)
        self.number_popover.add(content)
        self.number.connect("value-changed", lambda *_: self._changed(changed))
        self.number.connect("activate", lambda *_: self.number_popover.popdown())
        self.number_popover.connect("key-press-event", self._number_key_pressed)
        self.number_popover.connect("closed", self._commit_number, changed)
        self.set_value(None)

    def _mode(self, kind, changed):
        if self.updating:
            return
        if kind == self.mode == "limited":
            self._select(self.mode)
            self.number_before_edit = self.number.get_value_as_int()
            self.number.set_text(str(self.number_before_edit))
            self.number_popover.show_all()
            self.number_popover.popup()
            self.number.grab_focus()
            return
        if self.enabled():
            self.last_value = self.value()
        self._select(kind)
        if kind != "off":
            self.last_value = self.value()
        changed()

    def _number_key_pressed(self, _popover, event):
        if event.keyval != Gdk.KEY_Escape:
            return False
        self.dismiss_number_editor()
        return True

    def _commit_number(self, _popover, changed):
        if self.number_before_edit is None:
            return
        previous = self.value()
        self.number.update()
        self.number_before_edit = None
        self._select("limited")
        self.last_value = self.value()
        self.limited.set_label(str(self.last_value))
        if self.last_value != previous:
            changed()

    def dismiss_number_editor(self):
        if self.number_before_edit is None:
            return
        self.number.set_value(self.number_before_edit)
        self.number_before_edit = None
        self.number_popover.popdown()

    def _select(self, kind):
        self.mode = kind
        self.updating = True
        try:
            for key, button in self.modes.items():
                button.set_active(key == kind)
        finally:
            self.updating = False

    def _changed(self, changed):
        if self.updating or self.number_before_edit is not None:
            return
        self.limited.set_label(str(self.number.get_value_as_int()))
        changed()

    def enabled(self):
        return not hasattr(self, "off") or not self.off.get_active()

    @staticmethod
    def _size_infinity(button):
        text = GLib.markup_escape_text(button.get_label())
        button.get_child().set_markup(text.replace("∞", "<span size='x-large'>∞</span>"))

    def inherited_value(self, value):
        if self.inherit:
            self.default.set_label("Global default (" + ("∞" if value is None or value == -1 else str(value)) + ")")
            self._size_infinity(self.default)

    def value(self):
        if not self.enabled():
            return self.last_value
        if self.limited.get_active():
            if self.number_before_edit is not None:
                return self.number_before_edit
            return self.number.get_value_as_int()
        return -1 if self.inherit and self.unlimited.get_active() else None

    def set_value(self, value, *, enabled=True):
        kind = "default" if value is None and self.inherit else "unlimited" if value is None or value == -1 else "limited"
        mode = kind if enabled else "off"
        if self.number_before_edit is not None:
            if (mode, value) == (self.mode, self.last_value):
                return
            self.dismiss_number_editor()
        self.updating = True
        try:
            self.last_value = value
            if kind == "limited" and self.number.get_value() != value:
                self.number.set_value(value)
            self.limited.set_label(str(self.number.get_value_as_int()))
        finally:
            self.updating = False
        self._select(mode)


def wrapped(text=""):
    label = Gtk.Label(label=text, xalign=0)
    label.set_line_wrap(True)
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_max_width_chars(48)
    label.set_selectable(False)
    return label


class RecipientPanel(Gtk.Box):
    def __init__(self, picker):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.picker = picker
        self.updating = False
        self.rows = {}
        self.selected_keys = set()
        self.selected_key = None
        self.preview_key = None
        self.editor_target_key = None
        self.editing_followup_id = None
        self._followup_feedback_text = ""
        self._followup_feedback_level = "normal"
        self.selection_initialized = False
        self.ledger_error = ""
        self.ledger = None
        self.last_usage = {}
        self._cached_followups_by_key = {}
        self._cached_once_states = {}
        self._storage_revisions = RevisionTracker()
        self._queue_revisions = RevisionTracker()
        self._recipient_snapshot_generation = 0
        self._applied_storage_generation = 0
        self._destroyed = False
        picker_worker = getattr(picker, "storage_worker", None)
        self._owns_storage_worker = picker_worker is None
        self.storage_worker = picker_worker if picker_worker is not None else StorageWorker()
        self._rendered = None
        self.status_css = Gtk.CssProvider()
        self.status_palette = None
        self.get_style_context().add_provider_for_screen(self.get_screen(), self.status_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION+1)
        self.connect("style-updated", self._recolor_status)
        self.connect("destroy", self._on_destroy)
        self._recolor_status()
        css = Gtk.CssProvider()
        css.load_from_data(b"""
            @define-color recharge_target_off #b3261e;
            .target-passive { background-color: mix(@theme_base_color, @theme_bg_color, .55); }
            .target-passive .target-title, .target-passive .target-preview {
                color: @theme_text_color; opacity: 1; }
            .target-actions-off .target-title { font-style: normal; }
            label.target-passive-badge { border: 0; border-radius: 3px; padding: 0 4px; font-size: .85em; }
            .target-row { border-left: 4px solid transparent; }
            .target-row:selected { background-color: @theme_selected_bg_color;
                color: @theme_selected_fg_color; }
            .target-row:selected label, .target-row:selected .target-title {
                color: @theme_selected_fg_color; opacity: 1; }
            .target-row button { padding: 3px; }
            .target-row label.target-passive-badge, .target-row:selected label.target-passive-badge {
                background-color: @recharge_target_off; color: #ffffff; }
            .target-row label.target-passive-badge.target-recovery-off,
            .target-row:selected label.target-passive-badge.target-recovery-off {
                background-color: #8a6200; color: #ffffff; }
            label.target-kind-badge { border: 0; border-radius: 3px; padding: 0 5px; font-size: .82em; font-weight: bold; }
            .target-row label.target-kind-badge.kind-window,
            .target-row:selected label.target-kind-badge.kind-window {
                background-color: #7c5800; color: #ffffff; }
            .target-row label.target-kind-badge.kind-new-chat,
            .target-row:selected label.target-kind-badge.kind-new-chat {
                background-color: #0b57d0; color: #ffffff; }
            .followup-strip { margin-left: 4px; padding: 5px 8px; border-radius: 0 4px 4px 0; }
            .followup-item { background-color: @theme_base_color; padding: 4px 6px; border-radius: 4px; }
            button.followup-action { padding: 2px 5px; min-height: 22px; min-width: 24px; }
            button.followup-manage { padding: 1px 6px; min-height: 20px; font-size: .85em; }
            notebook.target-editor-tabs > header {
                background-color: mix(@theme_bg_color, @theme_fg_color, .04);
                border-bottom: 1px solid @borders;
            }
            notebook.target-editor-tabs > header > tabs > tab {
                padding: 4px 10px;
                background-color: transparent;
            }
            notebook.target-editor-tabs > header > tabs > tab:hover:not(:checked) {
                background-color: alpha(@theme_fg_color, .06);
            }
            notebook.target-editor-tabs > header > tabs > tab:checked {
                background-color: @theme_bg_color;
                border-bottom: 2px solid @theme_selected_bg_color;
                font-weight: bold;
            }
            notebook.target-editor-tabs > stack {
                background-color: @theme_bg_color;
                border: 1px solid @borders;
                border-top: 0;
                border-radius: 0 0 4px 4px;
                padding: 4px;
            }
            .editor-tab-passive { background-color: alpha(@theme_fg_color, .07); border-radius: 3px; padding: 1px 4px; }
            .editor-tab-passive label { font-style: italic; }
            .action-limit button.action-off:checked {
                background-image: none; transition: none;
                background-color: @recharge_target_off; color: #ffffff; border-color: @recharge_target_off; }
            .action-limit button.action-off:checked:hover { background-color: shade(@recharge_target_off, .88); }
            .action-limit button.action-off:checked label { color: #ffffff; opacity: 1; }
            .target-settings-preview label:disabled, .target-settings-preview checkbutton:disabled,
            .target-settings-preview button:disabled { color: @theme_fg_color; opacity: 1; }
            .target-settings-preview checkbutton:disabled check { opacity: 1; color: @theme_fg_color; }
            .target-save-passive { color: @theme_fg_color; }


            flowbox.target-heading > flowboxchild { padding: 0; }
            button.target-info { background-image: none; background-color: @theme_base_color;
                border: 1px solid alpha(@theme_text_color, .5); border-radius: 4px; }
            button.target-info, button.target-info image { color: @theme_text_color; }
            button.target-info:hover { background-color: mix(@theme_base_color, @theme_selected_bg_color, .18); }
            button.target-info:focus { box-shadow: inset 0 0 0 2px @theme_selected_bg_color; }
            .targets-group-header {
                background-color: mix(@theme_bg_color, @theme_fg_color, .045);
                border-bottom: 1px solid @borders;
                padding: 4px 8px;
            }
        """)
        self.get_style_context().add_provider_for_screen(self.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.heading_row = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=8, row_spacing=4, min_children_per_line=1, max_children_per_line=2)
        self.heading_row.get_style_context().add_class("target-heading")
        self.heading = Gtk.Label(xalign=0)
        self.heading.set_markup("<b>Targets &amp; actions</b>")
        self.heading.set_tooltip_text("Targets & actions")
        self.provider_filter = ProviderButtons(compact=True, purpose="Filter this target list only; hidden actions remain enabled")
        self.provider_filter.connect("changed", self._filter_changed)
        # Treat the complete tab group as one item: it moves below the heading
        # only when both items' natural widths cannot fit together.
        for widget in (self.heading, self.provider_filter):
            self.heading_row.add(widget)
            widget.get_parent().set_can_focus(False)

        self.pack_start(self.heading_row, False, False, 0)
        self.default_prompt = LimitControl(self._defaults_changed)
        self.default_goal = LimitControl(self._defaults_changed)
        self.default_controls = Gtk.Grid(column_spacing=6, row_spacing=4)
        self.default_controls.attach(Gtk.Label(label="Global limits per target:", xalign=0), 0, 0, 2, 1)
        for row, (caption, control) in enumerate((("Reactivate goals", self.default_goal), ("Send messages", self.default_prompt)), 1):
            self.default_controls.attach(Gtk.Label(label=caption, xalign=0), 0, row, 1, 1)
            self.default_controls.attach(control, 1, row, 1, 1)
        self.reset_all = WrappingButton(label="Reset counts for all")
        self.reset_all.set_tooltip_text("Reset message and Goal allowances for every target (Enter / Space)")
        self.reset_all.connect("clicked", self._reset_all)
        self.default_controls.set_tooltip_text("Manual and automatic sends share each target's allowance. Counts survive restarts. Zero stops an action; use the reset buttons to renew allowances.")
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE)
        self.list.set_filter_func(lambda row: self.provider_filter.get_active_id() in ("all", row.provider_id))
        self.list.set_activate_on_single_click(False)
        self.list.connect("selected-rows-changed", self._row_selected)
        self.list.connect("row-activated", self._row_activated)
        self.list.connect("button-press-event", self._target_context_press)
        self.list.set_tooltip_text("Choose a target to edit it. Ctrl+click toggles selection; Shift+click selects a range. Double-click or Enter removes a target and turns both actions off. Right-click opens target-only sending options (Up / Down)")
        self.list_scroller = Gtk.ScrolledWindow()
        self.list_scroller.set_shadow_type(Gtk.ShadowType.IN)
        self.list_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.list_scroller.set_size_request(250, 60)
        self.list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.ping_group = PingGroupSection(
            get_provider_filter=lambda: self.provider_filter.get_active_id(),
            get_quota=lambda provider: self.picker.quotas.get(provider),
            on_new=lambda: self.picker.new_ping(),
            on_edit=lambda ping: self.picker.new_ping(ping=ping),
            on_changed=self._pings_changed,
            on_message=lambda text, level="normal", provider=None: self.picker._message(text, level, provider=provider),
            on_quota_refresh=lambda: self.picker.refresh_quota(),
        )
        self._ping_providers_sig = ()
        self.empty_label = Gtk.Label(label="No targets for this provider", margin=12, wrap=True)
        self.empty_label.set_no_show_all(True)
        self.quota_empty_label = Gtk.Label(label="No quota pings for this provider", margin=12, wrap=True)
        self.quota_empty_label.set_no_show_all(True)
        self.list_container.pack_start(self.list, False, False, 0)
        self.list_container.pack_start(self.empty_label, False, False, 0)
        self.list_scroller.add(self.list_container)
        self.ping_scroller = Gtk.ScrolledWindow()
        self.ping_scroller.set_shadow_type(Gtk.ShadowType.IN)
        self.ping_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.ping_scroller.set_size_request(250, 60)
        self.ping_scroller.add(self.ping_group)
        self.ping_group.show()
        self.ping_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.ping_page.pack_start(self.ping_scroller, True, True, 0)
        self.ping_page.pack_start(self.quota_empty_label, False, False, 0)
        self.target_subtabs = Gtk.Notebook()
        self.target_subtabs.set_show_tabs(False)
        self.target_subtabs.set_show_border(False)
        self.target_subtabs.get_style_context().add_class("recipient-section-tabs")
        self.target_subtabs.get_accessible().set_name("Targets and actions sections")
        tab_css = Gtk.CssProvider()
        tab_css.load_from_data(b"""
            .recipient-section-tab-button {
                padding: 1px 4px;
                border: 1px solid mix(@theme_bg_color, @theme_text_color, .16);
                border-radius: 4px;
                background-color: @theme_bg_color;
            }
            .recipient-section-tab-button:hover {
                background-color: mix(@theme_bg_color, @theme_selected_bg_color, .14);
            }
            .recipient-section-tab-button:focus {
                border-color: @theme_selected_bg_color;
            }
            .recipient-section-tab-active {
                border-color: @theme_selected_bg_color;
                background-color: mix(@theme_bg_color, @theme_selected_bg_color, .2);
            }
            .recipient-section-tab-active label {
                color: @theme_text_color;
            }
            .recipient-section-tabs-header {
                border-bottom: 1px solid mix(@theme_bg_color, @theme_text_color, .2);
                background-color: @theme_bg_color;
            }
            .recipient-section-tab-count { opacity: .8; font-size: .9em; }
        """)
        self.target_subtabs.get_style_context().add_provider(
            tab_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
        )
        self._target_tab_css = tab_css
        self.editor = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        actions = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=8, row_spacing=4)
        self.actions = actions
        actions.set_max_children_per_line(3)
        actions.set_min_children_per_line(1)
        actions.set_homogeneous(False)
        self.reset = WrappingButton(label="Reset current target's counts")
        self.reset.set_tooltip_text("Reset both used allowances for this target. This never sends anything.")
        self.reset.connect("clicked", self._reset)
        self._action_height_update = 0
        self.transfer = TransferButton()
        self.transfer.set_sensitive(False)
        self.transfer.connect("clicked", picker.transfer_recipient)
        send_group = Gtk.Box(spacing=6)
        send_group.pack_start(self.transfer, False, False, 0)
        send_group.pack_start(picker.send_button, True, True, 0)
        self.action_buttons = (picker.send_button, self.reset_all, self.reset)
        for button in self.action_buttons:
            button.compact_natural_width = True
            button.set_valign(Gtk.Align.CENTER)
            if button is not picker.send_button:
                self._wrap_reset_label(button)
            child = ActionFlowBoxChild()
            child.add(send_group if button is picker.send_button else button)
            actions.add(child)
            button.connect("size-allocate", self._queue_action_heights)
        self.editor.pack_start(actions, False, False, 0)
        self.editor_notice = wrapped()
        self.editor_notice.set_no_show_all(True)
        self.editor.pack_start(self.editor_notice, False, False, 0)
        self.new_chat_settings = wrapped()
        self.new_chat_settings.get_style_context().add_class("dim-label")
        self.new_chat_settings.set_tooltip_text("Model and effort settings applied when this queued new chat is created.")
        self.new_chat_settings.set_no_show_all(True)
        self.editor.pack_start(self.new_chat_settings, False, False, 0)

        self.editor_tabs = Gtk.Notebook()
        self.editor_tabs.get_style_context().add_class("target-editor-tabs")
        self.editor_tabs.set_scrollable(False)
        self.editor_tabs.set_show_border(True)
        self.editor_tabs.get_accessible().set_name("Target configuration tabs")

        # Tab 0: Current recovery settings (preserves all existing widget attributes).
        self.recovery_tab = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        overrides = Gtk.Grid(column_spacing=6, row_spacing=4)
        self.recovery_overrides = overrides
        self.prompt_limit = LimitControl(self._editor_changed, inherit=True, off=True)
        self.goal_limit = LimitControl(self._editor_changed, inherit=True, off=True)
        for row, (caption, control) in enumerate((("Reactivate goals", self.goal_limit), ("Send messages", self.prompt_limit))):
            overrides.attach(Gtk.Label(label=caption, xalign=0), 0, row, 1, 1)
            overrides.attach(control, 1, row, 1, 1)
        self.recovery_tab.pack_start(overrides, False, False, 0)
        self.custom = Gtk.CheckButton(label="Use a custom message for this target")
        self.custom.set_tooltip_text("Override the default message for only this target; edits save automatically (Space)")
        self.custom.connect("toggled", self._custom_toggled)
        self.custom_row = Gtk.Box(spacing=4)
        self.custom_row.pack_start(self.custom, False, False, 0)
        self.save_status = Gtk.Image()
        self.save_status.set_can_focus(True)
        self.save_status_group = Gtk.Box(spacing=0)
        self.save_status_open = Gtk.Label(label="(")
        self.save_status_close = Gtk.Label(label=")")
        for widget in (self.save_status_open, self.save_status, self.save_status_close):
            self.save_status_group.pack_start(widget, False, False, 0)
        self.custom_row.pack_start(self.save_status_group, False, False, 0)
        self.recovery_tab.pack_start(self.custom_row, False, False, 0)
        self.once = Gtk.CheckButton(label="Send only once")
        self.once.set_tooltip_text("Use this custom message for one accepted send, then return to the default. Unconfirmed sends are not repeated (Space)")
        self.once.connect("toggled", self._once_changed)
        self.custom_row.pack_start(self.once, False, False, 0)
        self.message = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
        preview_css = Gtk.CssProvider()
        preview_css.load_from_data(b"textview.inherited-message, textview.inherited-message text { background-color: @theme_bg_color; color: @theme_fg_color; }")
        self.message.get_style_context().add_provider(preview_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.message.set_left_margin(4)
        self.message.set_right_margin(4)
        self.message_buffer = self.message.get_buffer()
        self.message_buffer.connect("changed", self._message_changed)
        self.message_scroller = Gtk.ScrolledWindow()
        self.message_scroller.set_shadow_type(Gtk.ShadowType.IN)
        self.message_scroller.set_size_request(120, 48)
        self.message_scroller.add(self.message)
        self.message_resize = picker.window_layout.region("custom_message", ResizableEditor(self.message_scroller, height=100))
        self.recovery_tab.pack_start(self.message_resize, False, False, 0)
        self.recovery_tab_label = Gtk.Label(label="Current recovery")
        self.recovery_tab_header = Gtk.Box(spacing=4)
        self.recovery_tab_header.pack_start(self.recovery_tab_label, False, False, 0)
        self.recovery_tab_header.set_tooltip_text("Configure current Send message / Resume goal actions, limits, and custom recovery text (Ctrl+PageUp / Ctrl+PageDown)")
        self.recovery_tab_header.show_all()
        self.editor_tabs.append_page(self.recovery_tab, self.recovery_tab_header)

        # Tab 1: Queued next follow-up messages and goals.
        self.followup_tab = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.followup_banner = wrapped()
        self.followup_banner.set_max_width_chars(56)
        self.followup_tab.pack_start(self.followup_banner, False, False, 0)

        self.followup_list_header = Gtk.Box(spacing=6)
        self.followup_list_title = Gtk.Label(xalign=0)
        self.followup_list_title.set_markup("<b>Queued sequence</b>")
        self.followup_list_header.pack_start(self.followup_list_title, True, True, 0)
        self.followup_clear_button = Gtk.Button(label="Clear finished")
        self.followup_clear_button.get_style_context().add_class("target-info")
        self.followup_clear_button.get_style_context().add_class("followup-manage")
        self.followup_clear_button.set_tooltip_text("Remove completed and failed history rows from this chat's follow-up queue (Enter / Space)")
        self.followup_clear_button.connect("clicked", self._clear_finished_followups)
        self.followup_clear_button.set_no_show_all(True)
        self.followup_list_header.pack_end(self.followup_clear_button, False, False, 0)
        self.followup_tab.pack_start(self.followup_list_header, False, False, 0)

        self.followup_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        # The scroller opts out of show_all while empty. Its list must still
        # be visible when the scroller is later enabled for stored messages.
        self.followup_list.show()
        self.followup_empty_label = wrapped("No queued follow-ups yet. Add a message or goal below to send automatically after current work finishes.")
        self.followup_empty_label.set_margin_start(6)
        self.followup_empty_label.set_margin_end(6)
        self.followup_empty_label.set_margin_top(6)
        self.followup_empty_label.set_margin_bottom(6)
        self.followup_empty_label.set_no_show_all(True)
        # The empty explanation lives outside the list scroller and the
        # scroller/pane are hidden while empty, so no blank stripe is
        # left between the heading and the explanation.
        self.followup_tab.pack_start(self.followup_empty_label, False, False, 0)
        self.followup_list_scroller = Gtk.ScrolledWindow()
        self.followup_list_scroller.set_shadow_type(Gtk.ShadowType.IN)
        self.followup_list_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.followup_list_scroller.set_propagate_natural_height(False)
        self.followup_list_scroller.set_no_show_all(True)
        self.followup_list_scroller.add(self.followup_list)
        self.followup_tab.pack_start(self.followup_list_scroller, False, False, 0)
        self.followup_list_user_sized = False
        self.followup_list_applying = False
        self._followup_fit_pending = False
        self._followup_fit_width = 0
        self.followup_list.connect("size-allocate", self._followup_list_allocated)
        self.followup_list_height = 151
        self.followup_row_height = 29
        self._apply_followup_list_height(self.followup_list_height)
        # Dot-grip divider under the list, in the same style as the other
        # dashboard dividers: drag (or arrow keys) to resize the list.
        self.followup_resize_handle = Gtk.DrawingArea()
        self.followup_resize_handle.set_size_request(-1, 14)
        self.followup_resize_handle.set_can_focus(True)
        self.followup_resize_handle.set_no_show_all(True)
        self.followup_resize_handle.set_tooltip_text(
            "Drag to resize the queued sequence list (Arrow keys when focused; double-click resets to fit five items)")
        self.followup_resize_handle.get_accessible().set_name("Resize queued sequence list")
        self.followup_resize_handle.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.followup_resize_handle.connect("draw", self._draw_followup_resize_handle)
        self.followup_resize_handle.connect("button-press-event", self._followup_resize_press)
        self.followup_resize_handle.connect("motion-notify-event", self._followup_resize_motion)
        self.followup_resize_handle.connect("button-release-event", self._followup_resize_release)
        self.followup_resize_handle.connect("key-press-event", self._followup_resize_key)
        self.followup_resize_handle.connect("enter-notify-event", self._followup_resize_hover, True)
        self.followup_resize_handle.connect("leave-notify-event", self._followup_resize_hover, False)
        self.followup_tab.pack_start(self.followup_resize_handle, False, False, 0)

        self.followup_composer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        composer_options = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=6, row_spacing=4)
        composer_options.set_min_children_per_line(1)
        composer_options.set_max_children_per_line(3)
        self.followup_kind = Gtk.ComboBoxText()
        self.followup_kind.append("message", "Message")
        self.followup_kind.append("goal", "Goal")
        self.followup_kind.set_active_id("message")
        self.followup_kind.set_tooltip_text("Choose whether to queue a follow-up Message or a new Goal objective")
        self.followup_kind.connect("changed", self._followup_kind_changed)
        self.followup_trigger = Gtk.ComboBoxText()
        self.followup_trigger.append("after_turn", "After current turn")
        self.followup_trigger.append("after_goal", "After current goal")
        self.followup_trigger.set_active_id("after_turn")
        self.followup_trigger.set_tooltip_text("Wait until the current turn finishes, or wait until the current Goal completes")
        self.followup_trigger.connect("changed", self._followup_options_changed)
        self.followup_native = Gtk.CheckButton(label="Codex native queue")
        self.followup_native.set_active(True)
        self.followup_native.set_tooltip_text("Push into Codex's native follow-up queue while a turn is running or right after Recharge starts one. Uncheck to let Recharge watch status instead.")
        self.followup_native.set_no_show_all(True)
        for widget in (self.followup_kind, self.followup_trigger, self.followup_native):
            composer_options.add(widget)
            widget.get_parent().set_can_focus(False)
        self.followup_composer.pack_start(composer_options, False, False, 0)

        self.followup_text = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.followup_text.get_style_context().add_provider(preview_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.followup_text.set_left_margin(4)
        self.followup_text.set_right_margin(4)
        self.followup_text.set_top_margin(3)
        self.followup_text.set_bottom_margin(3)
        self.followup_text.set_tooltip_text("Enter the follow-up message or goal objective to send after current work finishes (Ctrl+Enter to add/save)")
        self.followup_text.connect("key-press-event", self._followup_text_keypress)
        self.followup_text_buffer = self.followup_text.get_buffer()
        self.followup_text_scroller = Gtk.ScrolledWindow()
        self.followup_text_scroller.set_shadow_type(Gtk.ShadowType.IN)
        self.followup_text_scroller.set_size_request(120, 44)
        self.followup_text_scroller.add(self.followup_text)
        self.followup_text_resize = picker.window_layout.region("followup_message", ResizableEditor(self.followup_text_scroller, height=52))
        self.followup_composer.pack_start(self.followup_text_resize, False, False, 0)

        composer_buttons = Gtk.Box(spacing=6)
        self.followup_add_button = Gtk.Button.new_from_icon_name("list-add-symbolic", Gtk.IconSize.BUTTON)
        self.followup_add_button.set_label("Add to queue")
        self.followup_add_button.set_always_show_image(True)
        self.followup_add_button.get_style_context().add_class("target-info")
        self.followup_add_button.set_tooltip_text("Append this message or goal to the selected chat's follow-up queue (Ctrl+Enter)")
        self.followup_add_button.connect("clicked", self._save_followup)
        composer_buttons.pack_start(self.followup_add_button, False, False, 0)
        self.followup_cancel_edit_button = Gtk.Button(label="Cancel edit")
        self.followup_cancel_edit_button.get_style_context().add_class("target-info")
        self.followup_cancel_edit_button.set_tooltip_text("Discard edits and return to adding a new queued item (Esc)")
        self.followup_cancel_edit_button.connect("clicked", self._cancel_followup_edit)
        self.followup_cancel_edit_button.set_no_show_all(True)
        composer_buttons.pack_start(self.followup_cancel_edit_button, False, False, 0)
        self.followup_composer.pack_start(composer_buttons, False, False, 0)

        self.followup_feedback = wrapped()
        self.followup_feedback.set_no_show_all(True)
        self.followup_composer.pack_start(self.followup_feedback, False, False, 0)
        self.followup_tab.pack_start(self.followup_composer, False, False, 0)

        self.followup_tab_label = Gtk.Label(label="Queued next")
        self.followup_tab_header = Gtk.Box(spacing=4)
        self.followup_tab_header.pack_start(self.followup_tab_label, False, False, 0)
        self.followup_tab_header.set_tooltip_text("Manage follow-up messages and goals queued to run after this chat's current work finishes (Ctrl+PageUp / Ctrl+PageDown)")
        self.followup_tab_header.show_all()
        self.followup_tab_scroller = Gtk.ScrolledWindow()
        self.followup_tab_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.followup_tab_scroller.set_shadow_type(Gtk.ShadowType.NONE)
        self.followup_tab_scroller.set_propagate_natural_height(False)
        self.followup_tab_scroller.set_min_content_height(180)
        self.followup_tab_scroller.set_max_content_height(215)
        self.followup_tab_scroller.add(self.followup_tab)
        self.editor_tabs.append_page(self.followup_tab_scroller, self.followup_tab_header)
        self.editor.pack_start(self.editor_tabs, True, True, 0)
        self.editor_scroller = Gtk.ScrolledWindow()
        self.editor_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.editor_scroller.set_size_request(350, 120)
        self.editor_scroller.set_propagate_natural_height(True)
        self.editor_frame=Gtk.Frame()
        self.editor_frame.get_accessible().set_name("Selected target overrides")
        self.editor.set_border_width(4)
        self.editor_frame.add(self.editor)
        self.editor_scroller.add(self.editor_frame)
        self.split = picker.window_layout.pane("recipient_list_editor", self.list_scroller, self.editor_scroller, position="fit-second", resize_second=False)
        saved_panes = picker.window_layout.saved.get("panes", {})
        self._recipient_pane_user_sized = isinstance(saved_panes, dict) and "recipient_list_editor" in saved_panes
        self._recipient_pane_fit_pending = False
        self.split.set_tooltip_text("Drag the divider to resize the target list and editor; double-click it to fit the current tab")
        self.split.connect("button-press-event", self._recipient_pane_press)
        self.split.connect("key-press-event", self._recipient_pane_key)
        self.editor_tabs.connect("switch-page", self._recipient_tab_changed)
        self.chat_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.chat_page.pack_start(self.split, True, True, 0)
        self.chats_tab_label, self.chats_tab_title, self.chats_tab_count = self._section_tab_label(
            "Chats & targets", "0 targets", "system-users-symbolic"
        )
        self.pings_tab_label, self.pings_tab_title, self.pings_tab_count = self._section_tab_label(
            "Quota pings", "0 on · 0 paused", "appointment-soon-symbolic", self.chats_tab_label
        )
        self.target_subtabs.append_page(self.chat_page, Gtk.Label(label="Chats & targets"))
        self.target_subtabs.append_page(self.ping_page, Gtk.Label(label="Quota pings"))
        self.section_tab_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.section_tab_bar.set_homogeneous(True)
        self.section_tab_bar.get_style_context().add_class("recipient-section-tabs-header")
        for label, page_num in ((self.chats_tab_label, 0), (self.pings_tab_label, 1)):
            label.get_style_context().add_provider(tab_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            label.set_hexpand(True)
            label.connect("clicked", self._select_target_subtab, page_num)
            label.connect("key-press-event", self._target_subtab_key)
            self.section_tab_bar.pack_start(label, True, True, 0)
        self.target_subtabs.connect("switch-page", self._target_subtab_changed)
        self.target_subtabs.connect("key-press-event", self._target_subtab_key)
        self._target_subtab_syncing = False
        self._target_subtab_changed(self.target_subtabs, self.chat_page, 0)
        sections = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        sections.pack_start(self.section_tab_bar, False, False, 0)
        sections.pack_start(self.target_subtabs, True, True, 0)
        self.section_frame = Gtk.Frame()
        self.section_frame.set_shadow_type(Gtk.ShadowType.IN)
        self.section_frame.add(sections)
        self.pack_start(self.section_frame, True, True, 0)
        self.ping_group.refresh()
        self._ping_providers_sig = tuple(p.provider for p in self.ping_group.all_pings())
        self._sync_list_chrome()

    @staticmethod
    def _section_tab_label(title, count, icon_name, group=None):
        label = Gtk.RadioButton.new_from_widget(group) if group is not None else Gtk.RadioButton()
        label.set_mode(False)
        label.set_relief(Gtk.ReliefStyle.NONE)
        label.get_style_context().add_class("recipient-section-tab-button")
        label.set_tooltip_text(
            f"Show {title}. Press Left or Right from a page button, or Ctrl+PageUp / Ctrl+PageDown to switch pages."
        )
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        title_row.set_halign(Gtk.Align.CENTER)
        icon = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
        icon.set_pixel_size(14)
        title_label = Gtk.Label(label=title)
        title_row.pack_start(icon, False, False, 0)
        title_row.pack_start(title_label, False, False, 0)
        count_label = Gtk.Label(label=count)
        count_label.get_style_context().add_class("recipient-section-tab-count")
        content.pack_start(title_row, False, False, 0)
        content.pack_start(count_label, False, False, 0)
        label.add(content)
        label.set_halign(Gtk.Align.FILL)
        label.set_valign(Gtk.Align.CENTER)
        label.show_all()
        return label, title_label, count_label

    def _select_target_subtab(self, _button, page_num):
        if self._target_subtab_syncing:
            return
        if self.target_subtabs.get_current_page() == page_num:
            self._target_subtab_changed(
                self.target_subtabs,
                self.target_subtabs.get_nth_page(page_num),
                page_num,
            )
        else:
            self.target_subtabs.set_current_page(page_num)

    def _target_subtab_key(self, widget, event):
        control = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if event.keyval in (Gdk.KEY_Page_Up, Gdk.KEY_Page_Down) and control:
            direction = -1 if event.keyval == Gdk.KEY_Page_Up else 1
        elif event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right):
            direction = 1 if event.keyval == Gdk.KEY_Right else -1
        else:
            return False
        if (
            widget is self.target_subtabs
            and event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right)
            and self.get_toplevel().get_focus() is not self.target_subtabs
        ):
            return False
        current = self.target_subtabs.get_current_page()
        next_page = (current + direction) % 2
        self.target_subtabs.set_current_page(next_page)
        if widget is not self.target_subtabs:
            (self.chats_tab_label, self.pings_tab_label)[next_page].grab_focus()
        return True

    def _target_subtab_changed(self, _notebook, _page, page_num):
        if self._target_subtab_syncing:
            return
        self._target_subtab_syncing = True
        try:
            for index, label in enumerate((self.chats_tab_label, self.pings_tab_label)):
                context = label.get_style_context()
                if index == page_num:
                    context.add_class("recipient-section-tab-active")
                    label.set_active(True)
                else:
                    context.remove_class("recipient-section-tab-active")
                    label.set_active(False)
        finally:
            self._target_subtab_syncing = False

    def _recolor_status(self, *_):
        colors = status_colors(self)
        found, selected = self.get_style_context().lookup_color("theme_selected_bg_color")
        palette = (*colors.values(), selected.to_string() if found else "")
        if palette == self.status_palette:
            return
        self.status_palette = palette
        text = "#142018" if colors["success"] != "#137333" else "#ffffff"
        def linear(value):
            return value/12.92 if value <= .04045 else ((value+.055)/1.055)**2.4
        luminance = sum(weight*linear(value) for weight,value in zip((.2126,.7152,.0722),(selected.red,selected.green,selected.blue))) if found else 0
        selected_text = "#000000" if luminance > .179 else "#ffffff"
        dark = colors["success"] != "#137333"
        accent = "#64b5f6" if dark else "#0b57d0"
        strip_bg = "#1b2a3a" if dark else "#eef5fc"
        strip_fg = "#e8f1fa" if dark else "#13293d"
        strip_err_bg = "#3a1d1d" if dark else "#fdeeee"
        strip_err_fg = "#ffdad6" if dark else "#410e0b"
        self.status_css.load_from_data(f"""
            .target-row:selected label:not(.target-passive-badge):not(.target-kind-badge):not(.followup-strip-label),
            .target-row:selected .target-title {{ color: {selected_text}; }}
            .target-save-success {{ color: {colors['success']}; }}
            .target-save-warning {{ color: {colors['warning']}; }}
            .target-save-error {{ color: {colors['error']}; }}
            .action-limit button:checked:not(.action-off) {{ background-image: none; background-color: {colors['success']};
                color: {text}; border-color: {colors['success']}; }}
            .action-limit button:checked:not(.action-off):hover {{ background-color: shade({colors['success']}, .88); }}
            .followup-strip {{ background-color: {strip_bg}; border-left: 3px solid {accent}; color: {strip_fg}; }}
            .followup-strip .followup-strip-label {{ color: {strip_fg}; }}
            .followup-strip.followup-strip-error {{ background-color: {strip_err_bg}; border-left: 3px solid {colors['error']}; color: {strip_err_fg}; }}
            .followup-strip.followup-strip-error .followup-strip-label {{ color: {strip_err_fg}; }}
            button.followup-remove:hover:not(:disabled) {{ background-image: none; background-color: {colors["error"]}; color: {"#38110b" if colors["error"] == DARK_COLORS["error"] else "#ffffff"}; border-color: {colors["error"]}; }}
            button.followup-remove:hover:not(:disabled) image {{ color: {"#38110b" if colors["error"] == DARK_COLORS["error"] else "#ffffff"}; }}
            .followup-item {{ border-left: 3px solid {accent}; }}
            .followup-item.followup-item-error {{ border-left-color: {colors['error']}; }}
            .followup-item.followup-item-sent {{ border-left-color: {colors['success']}; }}
            label.followup-cancel-badge {{
                border-radius: 3px;
                padding: 1px 5px;
                font-size: .82em;
                font-weight: bold;
                border: 1px solid alpha(@theme_fg_color, .22);
            }}
            label.followup-cancel-badge.cancel-tone-warning {{
                color: {colors['warning']};
                border-color: {colors['warning']};
                background-color: alpha({colors['warning']}, .14);
            }}
            label.followup-cancel-badge.cancel-tone-error {{
                color: {colors['error']};
                border-color: {colors['error']};
                background-color: alpha({colors['error']}, .14);
            }}
            label.followup-cancel-badge.cancel-tone-info {{
                color: {accent};
                border-color: {accent};
                background-color: alpha({accent}, .14);
            }}
            label.followup-cancel-badge.cancel-tone-neutral {{
                color: @theme_fg_color;
                background-color: alpha(@theme_fg_color, .06);
            }}
            label.followup-cancel-badge.cancel-tone-muted {{
                color: alpha(@theme_fg_color, .75);
                background-color: transparent;
            }}
        """.encode())
        if hasattr(self, "recovery_tab_header") and hasattr(self, "view_config"):
            self._load_editor(self.view_config)

    def _on_destroy(self, *_):
        self._destroyed = True
        if self._owns_storage_worker:
            self.storage_worker.shutdown(wait=False)
        Gtk.StyleContext.remove_provider_for_screen(self.get_screen(), self.status_css)

    def flush_storage_worker(self, timeout: float = 2.0) -> bool:
        """Wait for queued background storage snapshot jobs to finish."""
        return self.storage_worker.flush(timeout=timeout)

    def request_storage_refresh(self, *, force: bool = False) -> int:
        """Load usage, follow-up, and one-use snapshots off the GTK thread."""
        if self._destroyed:
            return self._recipient_snapshot_generation
        self._recipient_snapshot_generation += 1
        gen = self._recipient_snapshot_generation
        selected = self.picker.selected
        target_key = self.selected_key or ""
        once_pairs = tuple(
            (t.key, t.custom_prompt_once)
            for t in selected.values()
            if t.custom_prompt is not None and t.custom_prompt_once
        )

        def job():
            latest = self._storage_revisions.current()
            if not force and self._cached_followups_by_key is not None and not self._storage_revisions.has_changed(
                "queue", "allowance", snapshot=latest
            ):
                return None
            return load_recipient_cache_bundle(
                generation=gen,
                target_key=target_key,
                once_pairs=once_pairs,
            )

        def done(bundle):
            if self._destroyed or bundle is None:
                return
            if bundle["generation"] < self._applied_storage_generation:
                return
            self._applied_storage_generation = bundle["generation"]
            self._storage_revisions.mark_seen(bundle["revisions"])
            self._queue_revisions.mark_seen(bundle["revisions"])
            self.last_usage = bundle["usage"]
            error = bundle["ledger_error"]
            if error and error != self.ledger_error:
                self.picker._message(error, "error")
            self.ledger_error = error
            self._cached_once_states = dict(bundle["once_states"])
            self._cached_followups_by_key = dict(bundle["followups_by_key"])
            self.render(only_changed=True, _refresh_storage=False)

        self.storage_worker.submit("recipient_storage", job, done)
        return gen

    def _usage(self):
        try:
            if self.ledger is None:
                self.ledger = UsageLedger()
            usage = self.ledger.snapshot()
            self.last_usage = usage
            self.ledger_error = ""
            return usage
        except Exception as exc:
            error = f"Cannot read delivery allowances: {exc}"
            if error != self.ledger_error:
                self.picker._message(error, "error")
            self.ledger_error = error
            return {}

    def _all_followups_by_key(self):
        grouped = {}
        try:
            for item in list_followups():
                grouped.setdefault(item.target_key, []).append(item)
        except Exception:
            pass
        return grouped

    def render(self, config=None, *, only_changed=False, _refresh_storage=True):
        config = config if config is not None else AppConfig.load()
        self.view_config = config
        selected = self.picker.selected
        if only_changed:
            # Periodic renders stay strictly non-blocking on the GTK main thread.
            if _refresh_storage:
                self.request_storage_refresh(force=False)
            usage = self.last_usage
            once_states = self._cached_once_states
            followups_by_key = self._cached_followups_by_key
        else:
            latest_revs = self._storage_revisions.current()
            if self._rendered is None or self._storage_revisions.has_changed("queue", "allowance", snapshot=latest_revs):
                usage = self._usage()
                once_states = {}
                once_pairs = [
                    (t.key, t.custom_prompt_once)
                    for t in selected.values()
                    if t.custom_prompt is not None and t.custom_prompt_once
                ]
                if once_pairs and not self.ledger_error:
                    try:
                        if self.ledger is None:
                            self.ledger = UsageLedger()
                        once_states = self.ledger.once_states(once_pairs)
                    except Exception:
                        once_states = {}
                followups_by_key = self._all_followups_by_key()
                self._cached_once_states = dict(once_states)
                self._cached_followups_by_key = dict(followups_by_key)
                self._storage_revisions.mark_seen(latest_revs)
                self._queue_revisions.mark_seen(latest_revs)
            else:
                usage = self.last_usage
                once_states = self._cached_once_states
                followups_by_key = self._cached_followups_by_key
        target = selected.get(self.selected_key) or self.picker.targets.get(self.preview_key)
        message_status = self.picker.custom_message_status(target, saved_config=config)
        prompt_text = self.picker._prompt_text()
        followup_sig = tuple(
            (k, tuple((i.id, i.kind, i.trigger, i.text, i.delivery_mode, i.position, i.status, i.detail) for i in items))
            for k, items in sorted(followups_by_key.items())
        )
        state = (selected.copy(), self.picker.preferences.copy(), self.selected_key, self.preview_key, target,
                 prompt_text, config.prompt_limit, config.goal_limit, usage, self.ledger_error,
                 self.status_palette, message_status, followup_sig, self.editing_followup_id,
                 self._followup_feedback_text, self._followup_feedback_level)
        if only_changed and state == self._rendered:
            return
        self._rendered = None
        self.updating = True
        try:
            self.default_prompt.set_value(config.prompt_limit)
            self.default_goal.set_value(config.goal_limit)
            for key in list(self.rows):
                if key not in selected:
                    self.list.remove(self.rows.pop(key))
            for key, target in selected.items():
                row = self.rows.get(key)
                if row is None:
                    row = Gtk.ListBoxRow()
                    row.key = key
                    row.provider_id = target.provider
                    row.expanded = False
                    row.preview_pending = False
                    row.custom_message = ""
                    row.get_style_context().add_class("target-row")
                    row.connect_after("draw", self._draw_health_border)
                    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, margin=8)
                    header = Gtk.Box(spacing=6)
                    row.title, row.plan, row.allowance, row.preview = [wrapped() for _ in range(4)]
                    row.allowance.set_line_wrap(False)
                    row.allowance.set_ellipsize(Pango.EllipsizeMode.END)
                    row.title.set_line_wrap(False)
                    row.title.set_ellipsize(Pango.EllipsizeMode.END)
                    row.provider = Gtk.Label(label=PROVIDER_NAMES[target.provider], valign=Gtk.Align.START)
                    row.provider.set_tooltip_text("Provider: " + PROVIDER_NAMES[target.provider])
                    row.title.set_hexpand(True)
                    header.pack_start(row.title, True, True, 0)
                    row.kind_badge = Gtk.Label(label="", valign=Gtk.Align.START)
                    row.kind_badge.get_style_context().add_class("target-kind-badge")
                    row.kind_badge.set_no_show_all(True)
                    header.pack_start(row.kind_badge, False, False, 0)
                    row.passive_badge = Gtk.Label(label="\u23f8 Off", valign=Gtk.Align.START)
                    row.passive_badge.get_style_context().add_class("target-passive-badge")
                    row.passive_badge.set_tooltip_text("Goal and Message are off. This chat stays in Targets & actions; nothing will be sent.")
                    row.passive_badge.set_no_show_all(True)
                    header.pack_start(row.passive_badge, False, False, 0)
                    header.pack_start(row.provider, False, False, 0)
                    row.allowance_box = Gtk.Box(spacing=6)
                    row.allowance.set_hexpand(True)
                    row.allowance_box.pack_start(row.allowance, True, True, 0)
                    row.preview_toggle = Gtk.Button(valign=Gtk.Align.START)
                    row.preview_toggle.set_relief(Gtk.ReliefStyle.NONE)
                    row.preview_toggle.get_style_context().add_class("target-info")
                    row.preview_toggle.set_image(Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU))
                    row.preview_toggle.set_no_show_all(True)
                    row.preview_toggle.connect("clicked", self._toggle_preview, row)
                    row.allowance_box.pack_end(row.preview_toggle, False, False, 0)
                    row.allowance_box.connect("size-allocate", self._queue_preview, row)
                    row.preview.set_max_width_chars(-1)
                    row.preview.set_width_chars(1)
                    row.preview.set_no_show_all(True)
                    for label, name in ((row.title, "title"), (row.preview, "preview")):
                        label.get_style_context().add_class("target-" + name)
                    row.indicator = Gtk.Button(relief=Gtk.ReliefStyle.NONE, valign=Gtk.Align.START)
                    row.indicator.get_style_context().add_class("target-info")
                    row.indicator.set_image(Gtk.Image.new_from_icon_name("dialog-information-symbolic", Gtk.IconSize.BUTTON))
                    row.details = Gtk.Popover.new(row.indicator)
                    row.explanation = wrapped()
                    row.explanation.set_margin_start(10)
                    row.explanation.set_margin_end(10)
                    row.explanation.set_margin_top(10)
                    row.explanation.set_margin_bottom(10)
                    row.details.add(row.explanation)
                    row.indicator.connect("clicked", lambda _button, current=row: self._show_details(current))
                    row.remove = Gtk.Button.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.BUTTON)
                    row.remove.get_style_context().add_class("target-info")
                    row.remove.get_style_context().add_class("followup-remove")
                    row.remove.get_accessible().set_name("Remove target")
                    row.remove.set_tooltip_text("Remove this target and its queued follow-ups, clear its custom message, and turn off Goal and Message. Limits are retained. Submitted or unconfirmed items require confirmation (Enter / Space)")
                    row.remove.connect("clicked", lambda _button, key=key: self.picker.remove_recipient(key))
                    icons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.START)
                    icons.pack_start(row.indicator, False, False, 0)
                    icons.pack_start(row.remove, False, False, 0)
                    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True)
                    outer = Gtk.Box(spacing=6)
                    outer.pack_start(content, True, True, 0)
                    outer.pack_start(icons, False, False, 0)
                    for widget in (header, row.plan, row.allowance_box, row.preview):
                        content.pack_start(widget, False, False, 0)
                    # Zone 2: visually separated nested Follow-Up Queue Strip (shown only when chat has follow-ups).
                    row.followup_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                    row.followup_box.set_margin_top(3)
                    row.followup_box.set_no_show_all(True)
                    row.followup_sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
                    row.followup_strip = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                    row.followup_strip.get_style_context().add_class("followup-strip")
                    strip_head = Gtk.Box(spacing=6)
                    row.followup_header = Gtk.Label(xalign=0)
                    row.followup_header.get_style_context().add_class("followup-strip-label")
                    row.followup_header.set_ellipsize(Pango.EllipsizeMode.END)
                    row.followup_manage = Gtk.Button(label="Manage")
                    row.followup_manage.get_style_context().add_class("target-info")
                    row.followup_manage.get_style_context().add_class("followup-manage")
                    row.followup_manage.set_tooltip_text("Open the Queued next tab to add, reorder, edit, or delete follow-ups for this chat (Enter / Space)")
                    row.followup_manage.connect("clicked", lambda _b, k=key: self._open_followup_tab(k))
                    strip_head.pack_start(row.followup_header, True, True, 0)
                    strip_head.pack_end(row.followup_manage, False, False, 0)
                    row.followup_items_label = wrapped()
                    row.followup_items_label.get_style_context().add_class("followup-strip-label")
                    row.followup_items_label.set_max_width_chars(-1)
                    row.followup_items_label.set_width_chars(1)
                    row.followup_strip.pack_start(strip_head, False, False, 0)
                    row.followup_strip.pack_start(row.followup_items_label, False, False, 0)
                    row.followup_box.pack_start(row.followup_sep, False, False, 0)
                    row.followup_box.pack_start(row.followup_strip, False, False, 0)
                    body.pack_start(outer, False, False, 0)
                    body.pack_start(row.followup_box, False, False, 0)
                    row.add(body)
                    self.list.add(row)
                    self.rows[key] = row
                    row.show_all()
                caption = target_caption(target)
                model_summary = _new_chat_model_summary(target)
                row.title.set_markup("<b>" + GLib.markup_escape_text(caption) + "</b>")
                row.title.set_tooltip_text(caption + "\n" + context_detail(target))
                row.set_tooltip_text("\n".join(part for part in (caption, context_detail(target), target.cwd, target.instance, model_summary) if part))
                kind_ctx = row.kind_badge.get_style_context()
                kind_ctx.remove_class("kind-window")
                kind_ctx.remove_class("kind-new-chat")
                if target.kind == "window":
                    row.kind_badge.set_text("Window")
                    kind_ctx.add_class("kind-window")
                    row.kind_badge.set_tooltip_text("Desktop window target: sends to whichever chat is active in this window; cannot verify goal or follow-up completion.")
                    row.kind_badge.set_visible(True)
                elif target.kind == "new_chat":
                    row.kind_badge.set_text("New chat")
                    kind_ctx.add_class("kind-new-chat")
                    badge_tip = "Queued new chat: creates a fresh chat automatically when monitoring is on and quota is available."
                    if model_summary:
                        badge_tip += "\n" + model_summary
                    row.kind_badge.set_tooltip_text(badge_tip)
                    row.kind_badge.set_visible(True)
                else:
                    row.kind_badge.set_visible(False)
                row_followups = followups_by_key.get(key, [])
                active_followups = [i for i in row_followups if i.status in {"queued", "dispatching", "native_queued"}]
                followup_issue = (
                    "uncertain" if any(i.status == "uncertain" for i in row_followups) else
                    "failed" if any(i.status == "failed" for i in row_followups) else ""
                )
                prompt, goal = target.signal_actions()
                passive_ctx = row.passive_badge.get_style_context()
                if not (prompt or goal):
                    if active_followups:
                        row.passive_badge.set_text("Recovery off")
                        passive_ctx.add_class("target-recovery-off")
                        row.passive_badge.set_tooltip_text("Current quota recovery is off; queued follow-ups below remain active while monitoring is on.")
                    else:
                        row.passive_badge.set_text("\u23f8 Off")
                        passive_ctx.remove_class("target-recovery-off")
                        row.passive_badge.set_tooltip_text("Goal and Message are off. This chat stays in Targets & actions; nothing will be sent.")
                    row.passive_badge.set_visible(True)
                else:
                    passive_ctx.remove_class("target-recovery-off")
                    row.passive_badge.set_visible(False)
                context = row.get_style_context()
                if prompt or goal:
                    context.remove_class("target-actions-off")
                else:
                    context.add_class("target-actions-off")
                pl, gl = effective_limit(target, "prompt", config), effective_limit(target, "goal", config)
                pu, gu = usage.get((key, "prompt"), Usage()), usage.get((key, "goal"), Usage())
                message = effective_message(target, prompt_text, once_states=once_states)
                row.automatic = recipient_readiness(target, config, usage, message, ledger_error=self.ledger_error)
                row.manual = recipient_readiness(target, config, usage, message, manual=True, ledger_error=self.ledger_error)
                row.health_ok = target_health(
                    target,
                    row.automatic,
                    queued_followups=len(active_followups),
                    followup_issue=followup_issue,
                )
                self._readiness(row)
                unfinished_followups = [item for item in row_followups if item.status != "sent"]
                original_message = message if unfinished_followups else None
                self._render_row_followups(row, target, row_followups, active_followups, followup_issue,
                                           original_message=original_message,
                                           original_off=not target.send_prompt)
                colors = status_colors(self)
                allowances, expanded_allowances, details = [], [], []
                for action, enabled, used, limit, override in (("Goal", goal, gu, gl, target.goal_limit),
                                                              ("Message", prompt, pu, pl, target.prompt_limit)):
                    if enabled:
                        caption = f"{action}: used {used.used} / " + ("∞" if limit is None else str(limit))
                        caption += " (override)" if override is not None else " (default)"
                        if used.uncertain:
                            caption += f" · {used.uncertain} unconfirmed"
                        text = GLib.markup_escape_text(caption).replace(action + ":", "<b>" + action + "</b>:", 1).replace("∞", "<span size='x-large'>∞</span>")
                        if limit is not None and used.used >= limit:
                            text = f"<span foreground='{colors['error']}' weight='bold'>⚠ {text}</span>"
                        elif used.uncertain:
                            text = f"<span foreground='{colors['warning']}'>⚠ {text}</span>"
                        expanded_text = text
                        if action == "Message" and target.custom_prompt is not None and not unfinished_followups:
                            preview = " ".join(message.splitlines()) or "(empty)"
                            once = " (<b>once</b>)" if target.custom_prompt_once else ""
                            expanded_text += "    |    <b>Custom</b> message" + once + ":"
                            text = expanded_text + " " + GLib.markup_escape_text(preview)
                            caption += "    |    Custom message" + (" (once)" if once else "") + ": " + message
                        allowances.append(text)
                        expanded_allowances.append(expanded_text)
                        details.append(caption)
                row.allowance_collapsed = "\n".join(allowances)
                row.allowance_expanded = "\n".join(expanded_allowances)
                row.allowance_box.set_no_show_all(True)
                row.allowance_box.set_visible(bool(allowances))
                row.allowance.set_tooltip_text("\n".join(details))
                row.custom_message = message if prompt and target.custom_prompt is not None and not unfinished_followups else ""
                if not row.custom_message:
                    row.expanded = False
                markup = row.allowance_expanded if row.expanded else row.allowance_collapsed
                if row.allowance.get_label() != markup:
                    row.allowance.set_markup(markup)
                row.preview.set_text(row.custom_message)
                self._queue_preview(row.allowance_box, None, row)
            if self.selected_key not in selected:
                self.selected_key = None if self.selection_initialized else next(iter(selected), None)
            self.list.invalidate_filter()
            self.ping_group.refresh(only_changed=True)
            self._ping_providers_sig = tuple(p.provider for p in self.ping_group.all_pings())
            self._update_provider_filter_counts()
            self.selected_keys.intersection_update(selected)
            if self.selected_key is not None and not self.selected_keys:
                self.selected_keys.add(self.selected_key)
            self.list.unselect_all()
            for key in self.selected_keys:
                self.list.select_row(self.rows[key])
            self._sync_list_chrome()
            self._load_editor(config, _followups_by_key=followups_by_key)
            self._update_reset_help(config, usage)
            self._rendered = state
        finally:
            self.updating = False

    def _update_provider_filter_counts(self):
        target_providers = [target.provider for target in self.picker.selected.values()]
        providers = list(target_providers)
        if hasattr(self, "ping_group"):
            providers.extend(ping.provider for ping in self.ping_group.all_pings())
        self.provider_filter.set_counts(providers)
        self.provider_filter.set_provider_order(Counter(providers), Counter(target_providers))

    def _sync_list_chrome(self):
        has_pings = hasattr(self, "ping_group") and self.ping_group.has_visible_pings()
        has_rows = bool(self._visible_rows())
        self.empty_label.set_visible(not has_rows)
        if hasattr(self, "quota_empty_label"):
            self.quota_empty_label.set_visible(not has_pings)
        if hasattr(self, "pings_tab_label"):
            targets = self._visible_rows()
            target_caption = f"{len(targets)} target" + ("s" if len(targets) != 1 else "")
            self.chats_tab_count.set_text(target_caption)
            self.chats_tab_label.get_accessible().set_name(
                f"Chats and targets ({target_caption})"
            )
            visible = self.ping_group.visible_pings()
            on = sum(1 for ping in visible if ping.enabled)
            caption = f"{on} on · {len(visible) - on} paused"
            self.pings_tab_count.set_text(caption)
            self.pings_tab_label.get_accessible().set_name(f"Quota pings ({caption})")

    def show_chat_tab(self):
        """Show Chats & targets after an explicit chat action."""
        self.target_subtabs.set_current_page(0)

    def show_quota_pings_tab(self):
        """Show Quota pings after an explicit ping action."""
        self.target_subtabs.set_current_page(1)

    def chat_tab_active(self):
        return self.target_subtabs.get_current_page() == 0

    def _pings_changed(self):
        self._ping_providers_sig = tuple(p.provider for p in self.ping_group.all_pings())
        self._update_provider_filter_counts()
        self.list.invalidate_filter()
        self._sync_list_chrome()

    def refresh_pings(self, *, only_changed=False):
        if not hasattr(self, "ping_group"):
            return False
        finished = self.ping_group.refresh(only_changed=only_changed)
        providers_sig = tuple(p.provider for p in self.ping_group.all_pings())
        if providers_sig != self._ping_providers_sig:
            self._ping_providers_sig = providers_sig
            self._update_provider_filter_counts()
            self.list.invalidate_filter()
        self._sync_list_chrome()
        return finished

    def _visible_rows(self):
        provider = self.provider_filter.get_active_id()
        return [row for row in self.rows.values() if provider in ("all", row.provider_id)]

    def _filter_changed(self, *_):
        if not hasattr(self, "list"):
            return
        self.updating = True
        try:
            self.list.invalidate_filter()
            if hasattr(self, "ping_group"):
                self.ping_group.apply_filter()
            rows = self._visible_rows()
            current = self.rows.get(self.selected_key)
            current = current if current in rows else next(iter(rows), None)
            self.selected_key = current.key if current else None
            self.list.unselect_all()
            self.selected_keys = {current.key} if current else set()
            self.list.select_row(current)
            self._sync_list_chrome()
            config = AppConfig.load()
            self._load_editor(config)
            self._update_reset_help(config)
        finally:
            self.updating = False

    def _queue_preview(self, _widget, _allocation, row):
        if row.preview_pending:
            return
        row.preview_pending = True
        def update():
            row.preview_pending = False
            if row.get_parent() is None:
                return False
            # Keep caption writes out of size allocation. A label write queues
            # another allocation, which would schedule this callback again.
            if not row.custom_message:
                row.preview.hide()
                row.preview_toggle.hide()
                return False
            layout = row.allowance.get_layout().copy()
            # Measure the collapsed caption even while its message is expanded.
            layout.set_markup(row.allowance_collapsed, -1)
            layout.set_width(-1)
            layout.set_ellipsize(Pango.EllipsizeMode.NONE)
            overflow = layout.get_pixel_size()[0] > row.allowance_box.get_allocated_width()
            row.preview.set_visible(row.expanded)
            row.preview_toggle.set_visible(row.expanded or overflow)
            icon = "pan-up-symbolic" if row.expanded else "pan-down-symbolic"
            if row.preview_toggle.get_image().get_icon_name()[0] != icon:
                row.preview_toggle.get_image().set_from_icon_name(icon, Gtk.IconSize.MENU)
            caption = "Shorten custom message" if row.expanded else "Expand custom message"
            accessible = row.preview_toggle.get_accessible()
            if accessible.get_name() != caption:
                accessible.set_name(caption)
                row.preview_toggle.set_tooltip_text(("Hide the full custom message" if row.expanded else "Show the full custom message") + " (Enter / Space)")
            return False
        GLib.idle_add(update)

    def _toggle_preview(self, _button, row):
        row.expanded = not row.expanded
        row.allowance.set_markup(row.allowance_expanded if row.expanded else row.allowance_collapsed)
        self._queue_preview(row.allowance_box, None, row)

    @staticmethod
    def _show_details(row):
        row.details.show_all()
        row.details.popup()

    def _readiness(self, row):
        colors = status_colors(self)
        goal_status = self.picker.selected[row.key].goal_status
        def caption(action):
            name = "Message" if action.action == "prompt" else "Goal"
            reason = action.reason
            if action.ready:
                return name + " ready"
            return reason if reason.startswith(name) else name + ": " + reason
        def summary(readiness):
            if not readiness.actions:
                return ""
            if all(action.issue == "desktop" for action in readiness.actions):
                reason = readiness.actions[0].reason.split(" Connection detail:")[0]
                # Keep the diagnostic readable over the filled selection too.
                backing = "#3b0b08" if colors["error"] == DARK_COLORS["error"] else "#fff0ee"
                return f"<span foreground='{colors['error']}' background='{backing}'>⚠ {GLib.markup_escape_text(reason)}</span>"
            parts = []
            for action in readiness.actions:
                if action.ready and not action.warning:
                    continue
                text = GLib.markup_escape_text(action.warning or caption(action))
                if action.state in {"blocked", "uncertain", "passive"}:
                    goal_issue = action.action == "goal" and action.issue in {"goal_status", "task_status"}
                    failed_goal = goal_issue and (action.state == "uncertain" or
                        action.issue == "goal_status" and goal_status not in {"Active", "Paused"})
                    color = colors["error" if action.state == "blocked" or failed_goal else "warning"]
                    text = f"<span foreground='{color}'>⚠ {text}</span>"
                parts.append(text)
            return " · ".join(parts)
        automatic, manual = summary(row.automatic), summary(row.manual)
        lines = (["Automatic / Send now: " + automatic] if automatic and automatic == manual else
                 (["Automatic: " + automatic] if automatic else []) + (["Send now: " + manual] if manual else []))
        if not row.automatic.actions:
            lines = ["Goal and Message are off"]
        row.plan.set_markup("\n".join(lines))
        row.plan.set_no_show_all(True)
        row.plan.set_visible(bool(lines))
        context = row.get_style_context()
        if row.automatic.ready:
            context.remove_class("target-passive")
        else:
            context.add_class("target-passive")
        actions = (*row.automatic.actions, *row.manual.actions)
        warning = any(action.state in {"blocked", "uncertain"} or action.warning or
                      action.state == "passive" and not action.reason.startswith("Already active") for action in actions)
        passive = any(not action.ready for action in actions) or not actions
        icon = "dialog-warning-symbolic" if warning else "dialog-information-symbolic" if passive else "dialog-information-symbolic"
        row.indicator.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
        row.indicator.set_no_show_all(True)
        row.indicator.set_visible(True)
        row.indicator.get_accessible().set_name("Target readiness: " +
            ("needs attention" if warning else "some actions passive" if passive else "ready"))
        detail = []
        for name, readiness in (("Automatic recovery", row.automatic), ("Send now", row.manual)):
            detail.append(name + ":")
            detail.extend("• " + caption(action) for action in readiness.actions)
            if not readiness.actions:
                detail.append("• No actions selected")
        notes = list(dict.fromkeys(action.warning for action in actions if action.warning))
        detail.extend(notes)
        detail.append("Preview uses the latest refresh and describes eligibility when quota is usable. Goal state, routing and allowances are verified at delivery.")
        explanation = "\n".join(detail)
        row.explanation.set_text(explanation)
        row.plan.set_tooltip_text(explanation)
        row.indicator.set_tooltip_text(explanation + "\nShow details (Enter / Space)")

    def refresh_health(self):
        runtime = self.picker.runtime or {}
        watch_on = bool(runtime.get("desktop_watch"))
        changed = False
        for key, row in self.rows.items():
            target = self.picker.selected.get(key)
            provider_error = self.picker.quota_errors.get(target.provider, "") if target else ""
            healthy = row.health_ok and not provider_error and not runtime.get("watch_error")
            level = ("success" if watch_on else "warning") if healthy else "error"
            if getattr(row, "health_level", None) != level:
                row.health_level = level
                row.queue_draw()
                changed = True
        return changed

    def _draw_health_border(self, row, cr):
        draw_target_border(cr, self, 0, row.get_allocated_height(), getattr(row, "health_level", "error"), inset=3)
        return False

    def _row_selected(self, _list):
        if self.updating:
            return
        keys = {row.key for row in self.list.get_selected_rows()}
        if self.picker._message_edit_timer:
            self.picker._flush_message_edit()
            self.updating = True
            try:
                self.list.unselect_all()
                for key in keys:
                    if key in self.rows:
                        self.list.select_row(self.rows[key])
            finally:
                self.updating = False
        added = keys - self.selected_keys
        self.selected_keys = keys
        if added:
            self.selected_key = next(row.key for row in self.list.get_selected_rows() if row.key in added)
        elif self.selected_key not in keys:
            self.selected_key = next((row.key for row in self.list.get_selected_rows()), None)
        self.selection_initialized = True
        self.updating = True
        try:
            if self.selected_key is not None:
                self.picker.highlight_recipient(self.selected_key)
            config = AppConfig.load()
            self._load_editor(config)
            self._update_reset_help(config)
        finally:
            self.updating = False

    def _target_context_press(self, _list, event):
        if event.type != Gdk.EventType.BUTTON_PRESS or event.button != 3:
            return False
        window = self.get_toplevel()
        origin = window.get_window().get_origin()
        list_position = self.list.translate_coordinates(window, 0, 0)
        if list_position is None:
            return False
        row = self.list.get_row_at_y(int(event.y_root - origin[-1] - list_position[1]))
        if row is None:
            return False
        target = self.picker.selected.get(row.key)
        if target is None:
            return False
        menu = Gtk.Menu()
        item = Gtk.MenuItem(label="Send signals to current target only")
        item.set_sensitive(not self.picker.busy and any(target.signal_actions()))
        item.connect("activate", lambda *_: self.picker.send_recipient(row.key))
        menu.append(item)
        menu.show_all()
        menu.connect("selection-done", lambda *_: menu.destroy())
        self.target_context_menu = menu
        menu.popup_at_pointer(event)
        return True

    def _row_activated(self, _list, row):
        if not self.updating:
            self.picker.remove_recipient(row.key)

    def select_recipient(self, key, *, preserve_selection=False, open_chat=True):
        if self.updating:
            return
        if self.picker._message_edit_timer:
            if key == self.selected_key and preserve_selection:
                return
            self.picker._flush_message_edit()
        if open_chat:
            self.show_chat_tab()
        self.updating = True
        self.selection_initialized = True
        try:
            self.selected_key = key if key in self.rows else None
            self.preview_key = key if key not in self.rows and key in self.picker.targets else None
            row = self.rows.get(self.selected_key)
            if not preserve_selection or self.selected_key not in self.selected_keys:
                self.list.unselect_all()
                self.selected_keys = {self.selected_key} if row else set()
                self.list.select_row(row)
            if row is not None:
                if not preserve_selection:
                    self.picker.highlight_recipient(row.key)
                y = row.translate_coordinates(self.list, 0, 0)[1]
                self.list_scroller.get_vadjustment().clamp_page(y, y + row.get_allocated_height())
            config = AppConfig.load()
            self._load_editor(config)
            self._update_reset_help(config)
        finally:
            self.updating = False

    def _load_editor(self, config, *, _followups_by_key=None):
        target = self.picker.selected.get(self.selected_key)
        editor_key = target.key if target is not None else None
        if editor_key != self.editor_target_key:
            from .text_undo import reset_text_undo
            reset_text_undo(self.message)
            self.prompt_limit.dismiss_number_editor()
            self.goal_limit.dismiss_number_editor()
            self.editing_followup_id = None
            self._followup_feedback_text = ""
            self._followup_feedback_level = "normal"
            self.followup_text_buffer.set_text("")
            self.editor_target_key = editor_key
        preview = target is None and self.preview_key in self.picker.targets
        if preview:
            target = self.picker.targets[self.preview_key]
        context = self.editor_frame.get_style_context()
        context.remove_class("target-settings-preview")
        if preview:
            context.add_class("target-settings-preview")
        self.editor_notice.set_text("Saved settings · not in Targets & actions. Add this chat with the arrow to edit or enable its actions." if preview else "")
        self.editor_notice.set_visible(preview)
        model_summary = _new_chat_model_summary(target)
        if model_summary:
            self.new_chat_settings.set_text("New chat: " + model_summary.replace(": ", " "))
            self.new_chat_settings.set_visible(True)
        else:
            self.new_chat_settings.set_text("")
            self.new_chat_settings.set_visible(False)
        editable = target is not None and not preview
        self.recovery_overrides.set_sensitive(editable)
        self.custom_row.set_sensitive(editable)
        self.message_resize.set_sensitive(editable)
        self.reset.set_sensitive(bool(self.selected_keys))
        self._update_recovery_tab_style(target, preview=preview, _followups_by_key=_followups_by_key)
        editor_items = (
            _followups_by_key.get(target.key, [])
            if (_followups_by_key is not None and target is not None)
            else ([] if _followups_by_key is not None else None)
        )
        self._render_followup_editor(target, editable=editable, preview=preview, items=editor_items)
        state, detail = self.picker.custom_message_status(target, saved_config=config)
        icon = {"saved": "emblem-ok-symbolic", "pending": "emblem-synchronizing-symbolic",
                "error": "dialog-error-symbolic", "unknown": "dialog-warning-symbolic", "default": "dialog-information-symbolic", "paused": "media-playback-pause-symbolic"}[state]
        level = "success" if state == "saved" else "error" if state == "error" else "passive" if state == "paused" else "warning"
        context = self.save_status.get_style_context()
        for old_level in ("success", "warning", "error", "passive"):
            context.remove_class("target-save-" + old_level)
        context.add_class("target-save-" + level)
        self.save_status.set_from_icon_name(icon, Gtk.IconSize.BUTTON)
        self.save_status.set_tooltip_text(detail)
        self.save_status_group.set_tooltip_text(detail)
        self.save_status.get_accessible().set_name("Custom message status: " + detail)
        self.prompt_limit.inherited_value(config.prompt_limit)
        self.goal_limit.inherited_value(config.goal_limit)
        if target is None:
            self.custom.set_active(False)
            self.once.set_active(False)
            self.prompt_limit.set_value(None, enabled=False)
            self.goal_limit.set_value(None, enabled=False)
            self.message_buffer.set_text("")
            self._set_custom_appearance(False)
            return
        self.prompt_limit.set_value(target.prompt_limit, enabled=target.send_prompt and not preview)
        self.goal_limit.set_value(target.goal_limit, enabled=target.send_goal and not preview)
        goal_capable = (
            target.kind == "thread"
            or (target.kind == "session" and target.provider == "antigravity")
            or (target.kind == "new_chat" and bool((target.new_chat or {}).get("goal")))
        )
        for kind, button in self.goal_limit.modes.items():
            button.set_sensitive(not preview and (goal_capable or kind == "off"))
        self.custom.set_active(target.custom_prompt is not None)
        self.once.set_active(bool(target.custom_prompt_once))
        self.once.set_sensitive(target.custom_prompt is not None)
        self._set_custom_appearance(target.custom_prompt is not None and not preview)
        if preview:
            self.message_resize.set_sensitive(True)
            self.message.set_tooltip_text("Saved message preview. Add this chat to Targets & actions to edit it.")
        text = effective_message(target, self.picker._prompt_text())
        current = self.message_buffer.get_text(*self.message_buffer.get_bounds(), True)
        if current != text:
            self.message_buffer.set_text(text)

    def _defaults_changed(self):
        if self.updating:
            return
        try:
            config = AppConfig.update(
                prompt_limit=self.default_prompt.value(),
                goal_limit=self.default_goal.value(),
            )
            self.picker.config = config
            self.picker._summary()
            self.picker.poll_runtime()
        except Exception as exc:
            self.default_prompt.set_value(self.picker.config.prompt_limit)
            self.default_goal.set_value(self.picker.config.goal_limit)
            self.picker._message(f"Could not save default limits: {exc}", "error")

    def _editor_changed(self, *_):
        if self.updating:
            return
        target = self.picker.selected.get(self.selected_key)
        if target is None:
            return
        self.picker.update_recipient(replace(target, send_prompt=self.prompt_limit.enabled(), send_goal=self.goal_limit.enabled(),
            prompt_limit=self.prompt_limit.value(), goal_limit=self.goal_limit.value()))

    def _set_custom_appearance(self, enabled):
        self.once.set_sensitive(enabled)
        self.message.set_editable(enabled)
        self.message.set_cursor_visible(enabled)
        context = self.message.get_style_context()
        if enabled:
            context.remove_class("inherited-message")
        else:
            context.add_class("inherited-message")
        self.message.set_tooltip_text("Custom message for this target" if enabled else
            "Default message preview. Enable the custom message checkbox to edit this target's message.")

    def _custom_toggled(self, *_):
        if self.updating:
            return
        target = self.picker.selected.get(self.selected_key)
        if target is not None:
            self._set_custom_appearance(self.custom.get_active())
            self.picker.update_recipient(replace(target, custom_prompt=effective_message(target, self.picker._prompt_text()) if self.custom.get_active() else None,
                custom_prompt_once=str(uuid4()) if self.custom.get_active() and self.once.get_active() else ""))

    def _once_changed(self, *_):
        if self.updating:
            return
        target = self.picker.selected.get(self.selected_key)
        if target is not None and target.custom_prompt is not None:
            runtime = self.picker.runtime or {}
            if self.once.get_active() and (runtime.get("desktop_watch") or runtime.get("watch_requested")) and not runtime.get("one_use_messages"):
                self.updating = True
                self.once.set_active(False)
                self.updating = False
                self.picker._message("Restart the tray before enabling Send only once for an active watch.", "error")
                return
            self.picker.update_recipient(replace(target, custom_prompt_once=str(uuid4()) if self.once.get_active() else ""))

    def _message_changed(self, *_):
        if self.updating or not self.custom.get_active():
            return
        target = self.picker.selected.get(self.selected_key)
        if target is not None:
            target = replace(target, custom_prompt=self.message_buffer.get_text(*self.message_buffer.get_bounds(), True),
                custom_prompt_once=str(uuid4()) if self.once.get_active() else "")
            self.picker.preferences[target.key] = target
            self.picker.targets[target.key] = target
            self.picker.selected[target.key] = target
            self.picker._save_message_edit()
            self.refresh_message_previews(target.key)

    def refresh_message_previews(self, key=None):
        selected = self.picker.selected.get(self.selected_key) or self.picker.targets.get(self.preview_key)
        if key is None and selected is not None and selected.custom_prompt is None:
            self.updating = True
            try:
                self.message_buffer.set_text(self.picker._prompt_text())
            finally:
                self.updating = False
        for target_key, target in self.picker.selected.items():
            if key is not None and target_key != key:
                continue
            if key is None and target.custom_prompt is not None:
                continue
            row = self.rows.get(target_key)
            if row is None:
                continue
            message = effective_message(target, self.picker._prompt_text())
            items = self._cached_followups_by_key.get(target_key, ())
            active = [item for item in items if item.status in {"queued", "dispatching", "native_queued"}]
            issue = "uncertain" if any(item.status == "uncertain" for item in items) else "failed" if any(item.status == "failed" for item in items) else ""
            row.automatic = recipient_readiness(target, self.picker.config, self.last_usage, message, ledger_error=self.ledger_error)
            row.manual = recipient_readiness(target, self.picker.config, self.last_usage, message, manual=True, ledger_error=self.ledger_error)
            row.health_ok = target_health(target, row.automatic, queued_followups=len(active), followup_issue=issue)
            self._readiness(row)
            unfinished = any(item.status != "sent" for item in items)
            if unfinished:
                self._render_row_followups(row, target, items, active, issue, original_message=message, original_off=not target.send_prompt)
            elif target.send_prompt and target.custom_prompt is not None:
                row.custom_message = message
                row.preview.set_text(message)
                preview = " ".join(message.splitlines()) or "(empty)"
                row.allowance_collapsed = row.allowance_expanded + " " + GLib.markup_escape_text(preview)
                row.allowance.set_markup(row.allowance_expanded if row.expanded else row.allowance_collapsed)
                tip_prefix = (row.allowance.get_tooltip_text() or "").split("Custom message", 1)[0]
                once = " (once)" if target.custom_prompt_once else ""
                row.allowance.set_tooltip_text(tip_prefix + "Custom message" + once + ": " + message)
                self._queue_preview(row.allowance_box, None, row)
            if target_key == self.selected_key:
                for item_row in self.followup_list.get_children():
                    if getattr(item_row, "item_id", None) == "original_message":
                        item_row.message_label.set_text(" ".join(message.splitlines()).strip() or "(empty)")
                        item_row.message_label.set_tooltip_text(message or "(empty)")
                        break

    def _queue_action_heights(self, *_):
        if not self._action_height_update:
            self._action_height_update = GLib.idle_add(self._update_action_heights)

    def _update_action_heights(self):
        self._action_height_update = 0
        # FlowBox sizes each row independently. Measure the captions at their
        # allocated widths so buttons on different rows still match.
        height = max(WrappingButton.do_get_preferred_height_for_width(button, max(1, button.get_allocated_width()))[0]
                     for button in self.action_buttons)
        for button in self.action_buttons:
            if button.get_size_request().height != height:
                button.set_size_request(-1, height)
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _wrap_reset_label(button):
        label = WrappingButton._label(button)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_max_width_chars(16)
        label.set_justify(Gtk.Justification.CENTER)

    def _update_reset_help(self, config, usage=None):
        if usage is None:
            usage = self._usage()
        count = len(self.selected_keys)
        self.reset.set_label(f"Reset current targets' ({count}) counts" if count > 1 else "Reset current target's counts")
        self._wrap_reset_label(self.reset)
        for button, all_recipients in ((self.reset, False), (self.reset_all, True)):
            button.set_tooltip_text(self._reset_help(all_recipients, config, usage))
            if not getattr(button, "reset_help_connected", False):
                button.connect("query-tooltip", self._reset_tooltip, all_recipients)
                button.reset_help_connected = True

    def _reset_tooltip(self, _button, _x, _y, _keyboard, tooltip, all_recipients):
        tooltip.set_text(self._reset_help(all_recipients, AppConfig.load(), self._usage()))
        return True

    def _reset_help(self, all_recipients, config, usage):
        if self.ledger_error:
            return self.ledger_error + " Counts cannot be previewed or reset safely until the ledger is readable."
        keys = ({key for key, _action in usage} | set(self.picker.selected)) if all_recipients else set(self.selected_keys)
        scope = "all stored targets (including hidden and removed targets with counts)" if all_recipients else "the selected targets only"
        lines = [f"Reset Goal and Message counts for {len(keys)} target(s): {scope}."]
        for key in sorted(keys):
            target = self.picker.selected.get(key) or self.picker.targets.get(key) or self.picker.preferences.get(key)
            name = " · ".join(part for part in (target_caption(target), target.instance) if part) if target else key
            lines.append(name + (f" (ID: {target.id})" if target else ""))
            for action, label in (("goal", "Goal"), ("prompt", "Message")):
                old = usage.get((key, action), Usage())
                detail = f"  {label}: used {old.used} → 0; unconfirmed {old.uncertain} → 0."
                if target:
                    limit = effective_limit(target, action, config)
                    detail += " Allowance remains unlimited." if limit is None else f" Remaining {max(0, limit-old.used)} → {limit} of {limit}."
                lines.append(detail)
        lines.append("Limits, action choices and custom messages stay unchanged. Completed one-use messages are not rearmed. Nothing is sent. Live deliveries must finish first. (Enter / Space)")
        return "\n".join(lines)

    def _reset(self, *_):
        if not self.selected_keys:
            return
        try:
            (self.ledger or UsageLedger()).reset(self.selected_keys)
            self.picker._message(f"Counts reset for {len(self.selected_keys)} target(s). No signals sent.")
            self.render()
        except Exception as exc:
            self.picker._message(str(exc), "error")

    def _reset_all(self, *_):
        try:
            ledger = self.ledger or UsageLedger()
            ledger.reset({key for key, _action in ledger.snapshot()})
            self.picker._message("All target counts reset. No signals sent.")
            self.render()
        except Exception as exc:
            self.picker._message(str(exc), "error")

    def _open_followup_tab(self, key):
        self.show_chat_tab()
        self.select_recipient(key)
        self.editor_tabs.set_current_page(1)
        if self.followup_composer.get_sensitive():
            self.followup_text.grab_focus()

    def _edit_original_message(self, _button):
        self.editor_tabs.set_current_page(0)
        if not self.custom.get_active():
            self.custom.set_active(True)
        self.message.grab_focus()

    @staticmethod
    def _followup_status_badge(status, colors):
        return followup_status_badge(status, colors)

    def _render_row_followups(self, row, target, items, active_items, followup_issue, *, original_message=None, original_off=False):
        if not items:
            row.followup_box.set_visible(False)
            return
        colors = status_colors(self)
        strip = followup_row_strip_content(items, active_items, followup_issue, colors,
                                           original_message=original_message, original_off=original_off,
                                           original_meta=self._original_message_meta(target))
        strip_ctx = row.followup_strip.get_style_context()
        if strip["is_error"]:
            strip_ctx.add_class("followup-strip-error")
        else:
            strip_ctx.remove_class("followup-strip-error")
        row.followup_header.set_markup(strip["header_markup"])
        row.followup_items_label.set_markup(strip["items_markup"])
        row.followup_strip.set_tooltip_text(strip["tooltip"])
        row.followup_sep.show()
        row.followup_strip.show_all()
        row.followup_box.set_visible(True)

    @staticmethod
    def _original_message_meta(target):
        if target is None:
            return None
        if target.custom_prompt is None:
            return "Default"
        return "Once" if target.custom_prompt_once else "Custom"

    def _set_followup_feedback(self, text="", level="normal"):
        self._followup_feedback_text = text
        self._followup_feedback_level = level
        if not text:
            self.followup_feedback.set_visible(False)
            return
        content, is_markup = followup_feedback_markup(text, level, status_colors(self))
        if is_markup:
            self.followup_feedback.set_markup(content)
        else:
            self.followup_feedback.set_text(content)
        self.followup_feedback.set_visible(True)

    def _style_editor_tab(self, header, label, text, *, level="normal", passive=False):
        colors = status_colors(self)
        ctx = header.get_style_context()
        if passive:
            ctx.add_class("editor-tab-passive")
        else:
            ctx.remove_class("editor-tab-passive")
        header.set_sensitive(not passive)
        escaped = GLib.markup_escape_text(text)
        markup = f"<span foreground='{colors[level]}'>{escaped}</span>" if (level in colors and not passive) else escaped
        if label.get_label() != markup:
            label.set_markup(markup)

    def _update_recovery_tab_style(self, target, *, preview=False, _followups_by_key=None):
        if target is None or preview:
            self._style_editor_tab(self.recovery_tab_header, self.recovery_tab_label, "Current recovery", passive=True)
            return
        prompt, goal = target.signal_actions()
        row = self.rows.get(target.key)
        if not (prompt or goal):
            if _followups_by_key is not None:
                tab_items = _followups_by_key.get(target.key, ())
            else:
                tab_items = self._cached_followups_by_key.get(target.key, ())
            has_queue = any(i.status in {"queued", "dispatching", "native_queued"} for i in tab_items)
            level = "normal" if has_queue else "error"
            self._style_editor_tab(self.recovery_tab_header, self.recovery_tab_label, "Current recovery", level=level, passive=has_queue)
            return
        if row is not None and hasattr(row, "automatic"):
            actions = (*row.automatic.actions, *row.manual.actions)
            if any(a.state == "blocked" for a in actions):
                level = "error"
            elif any(a.state in {"uncertain", "passive"} or a.warning for a in actions):
                level = "warning"
            else:
                level = "success"
        else:
            level = "success"
        self._style_editor_tab(self.recovery_tab_header, self.recovery_tab_label, "Current recovery", level=level)

    def _apply_followup_list_height(self, height):
        self.followup_list_height = max(self.followup_row_height, int(height))
        # GTK requires min <= max at all times, so grow max-first and
        # shrink min-first.
        if self.followup_list_height >= self.followup_list_scroller.get_min_content_height():
            self.followup_list_scroller.set_max_content_height(self.followup_list_height)
            self.followup_list_scroller.set_min_content_height(self.followup_list_height)
        else:
            self.followup_list_scroller.set_min_content_height(self.followup_list_height)
            self.followup_list_scroller.set_max_content_height(self.followup_list_height)

    def _schedule_followup_fit(self):
        if not self._followup_fit_pending:
            self._followup_fit_pending = True
            GLib.idle_add(self._fit_followup_list)

    def _followup_list_allocated(self, _widget, allocation):
        if allocation.width > 1 and allocation.width != self._followup_fit_width:
            self._followup_fit_width = allocation.width
            if not self.followup_list_user_sized:
                self._schedule_followup_fit()

    def _fit_followup_list(self):
        """Fit the first five rows at their allocated width unless manually sized."""
        self._followup_fit_pending = False
        if self.followup_list_user_sized or not self.followup_list_scroller.get_visible():
            return False
        rows = self.followup_list.get_children()
        width = self.followup_list.get_allocated_width()
        if not rows or width <= 1:
            return False
        heights = [row.get_preferred_height_for_width(width)[1] for row in rows[:5]]
        self.followup_row_height = heights[0] or 29
        self._apply_followup_list_height(sum(heights) + 6)
        banner = self.followup_banner.get_preferred_height_for_width(width)[1]
        header = self.followup_list_header.get_preferred_height_for_width(width)[1]
        self.followup_tab_scroller.set_max_content_height(max(180, banner + header + self.followup_list_height + 12))
        if self.editor_tabs.get_current_page() == 1:
            self._schedule_recipient_pane_fit()
        return False

    def _recipient_tab_changed(self, _notebook, _page, page_num):
        self.followup_tab_scroller.set_propagate_natural_height(page_num == 1)
        self._schedule_recipient_pane_fit()

    def _schedule_recipient_pane_fit(self):
        if not self._recipient_pane_user_sized and not self._recipient_pane_fit_pending:
            self._recipient_pane_fit_pending = True
            GLib.idle_add(self._fit_recipient_pane)

    def _fit_recipient_pane(self):
        self._recipient_pane_fit_pending = False
        if self._recipient_pane_user_sized or not self.split.get_mapped():
            return False
        extent = self.split.get_allocated_height()
        handle = max(0, extent - self.list_scroller.get_allocated_height() - self.editor_scroller.get_allocated_height())
        natural = self.editor_scroller.get_preferred_height_for_width(max(1, self.split.get_allocated_width()))[1]
        position = max(self.list_scroller.get_preferred_height()[0], extent - natural - handle)
        if abs(self.split.get_position() - position) > 1:
            self.split.set_position(position)
        return False

    def _recipient_pane_press(self, pane, event):
        if event.window != pane.get_handle_window() or event.button != 1:
            return False
        if event.type == Gdk.EventType.DOUBLE_BUTTON_PRESS:
            self._recipient_pane_user_sized = False
            self._schedule_recipient_pane_fit()
            return True
        self._recipient_pane_user_sized = True
        return False

    def _recipient_pane_key(self, pane, event):
        if pane.has_focus() and event.keyval in (Gdk.KEY_Up, Gdk.KEY_Down, Gdk.KEY_Home, Gdk.KEY_End):
            self._recipient_pane_user_sized = True
        return False

    def _draw_followup_resize_handle(self, widget, cr):
        width = widget.get_allocated_width()
        height = widget.get_allocated_height()
        context = widget.get_style_context()
        color = context.get_color(Gtk.StateFlags.NORMAL)
        hover = widget.get_state_flags() & Gtk.StateFlags.PRELIGHT
        cr.set_source_rgba(color.red, color.green, color.blue, 0.55 if hover else 0.35)
        cr.set_line_width(1)
        cr.move_to(0, height / 2)
        cr.line_to(width, height / 2)
        cr.stroke()
        cr.set_source_rgba(color.red, color.green, color.blue, 0.9 if hover else 0.6)
        for offset in (-10, 0, 10):
            cr.arc(width / 2 + offset, height / 2, 2, 0, 6.2832)
            cr.fill()
        if widget.has_focus():
            Gtk.render_focus(context, cr, 0, 0, width, height)
        return False

    def _followup_resize_hover(self, widget, _event, inside):
        if inside:
            widget.set_state_flags(Gtk.StateFlags.PRELIGHT, False)
        else:
            widget.unset_state_flags(Gtk.StateFlags.PRELIGHT)
        if widget.get_window():
            cursor = Gdk.Cursor.new_for_display(widget.get_display(), Gdk.CursorType.SB_V_DOUBLE_ARROW) \
                if inside else None
            widget.get_window().set_cursor(cursor)
        widget.queue_draw()
        return False

    def _followup_resize_press(self, widget, event):
        if event.button != 1:
            return False
        widget.grab_focus()
        if event.type == Gdk.EventType.DOUBLE_BUTTON_PRESS:
            self.followup_resize_drag = None
            if widget.has_grab():
                widget.grab_remove()
            self.followup_list_user_sized = False
            rows = self.followup_list.get_children()
            if rows:
                self.followup_row_height = rows[0].get_preferred_height()[1] or self.followup_row_height
            self._schedule_followup_fit()
            return True
        self.followup_resize_drag = (event.y_root, self.followup_list_height)
        widget.grab_add()
        return True

    def _followup_resize_motion(self, widget, event):
        drag = getattr(self, "followup_resize_drag", None)
        if drag is None:
            return False
        start_y, start_height = drag
        height = start_height + event.y_root - start_y
        self.followup_list_user_sized = True
        self._apply_followup_list_height(clamp_followup_list_height(height, self.followup_row_height))
        return True

    def _followup_resize_release(self, widget, _event):
        if getattr(self, "followup_resize_drag", None) is not None:
            self.followup_resize_drag = None
            widget.grab_remove()
            return True
        return False

    def _followup_resize_key(self, widget, event):
        steps = {Gdk.KEY_Up: -12, Gdk.KEY_Down: 12}
        if event.keyval not in steps:
            return False
        step = steps[event.keyval] * (4 if event.state & Gdk.ModifierType.SHIFT_MASK else 1)
        self.followup_list_user_sized = True
        self._apply_followup_list_height(
            clamp_followup_list_height(self.followup_list_height + step, self.followup_row_height))
        return True

    def _render_followup_editor(self, target, *, editable, preview=False, items=None):
        self.followup_item_rows = {}
        for child in list(self.followup_list.get_children()):
            self.followup_list.remove(child)
        cap = provider_queue_capability(target)
        if items is None:
            if target is not None:
                latest_q = self._queue_revisions.current()
                if self._queue_revisions.has_changed("queue", snapshot=latest_q):
                    try:
                        fresh_items = list_followups(target.key)
                    except Exception:
                        fresh_items = []
                    self._cached_followups_by_key[target.key] = fresh_items
                    self._queue_revisions.mark_seen(latest_q)
                    items = fresh_items
                else:
                    items = self._cached_followups_by_key.get(target.key, [])
            else:
                items = []
        tab_text, tab_level, tab_passive = followup_tab_summary(
            items, supported=cap.supported, target_present=target is not None, preview=preview
        )
        self._style_editor_tab(self.followup_tab_header, self.followup_tab_label, tab_text, level=tab_level, passive=tab_passive)

        colors = status_colors(self)
        banner_content, banner_is_markup = followup_banner_content(target, cap, colors)
        if banner_is_markup:
            self.followup_banner.set_markup(banner_content)
        else:
            self.followup_banner.set_text(banner_content)

        has_sequence = any(i.status != "sent" for i in items)
        original_message = effective_message(target, self.picker._prompt_text()) if target is not None and has_sequence else None
        original_meta = self._original_message_meta(target) if original_message is not None else None
        queued_ids = [i.id for i in items if i.status == "queued"]
        if original_message is not None:
            original_row = Gtk.ListBoxRow()
            original_row.item_id = "original_message"
            content = Gtk.Box(spacing=6)
            content.get_style_context().add_class("followup-item")
            heading = wrapped()
            off = " · Off" if not target.send_prompt else ""
            metadata = f" · {original_meta}" if original_meta else ""
            heading.set_markup(f"<b>#1 Original message{metadata}{off}</b>")
            original_row.heading = heading
            text = Gtk.Label(xalign=0)
            text.set_ellipsize(Pango.EllipsizeMode.END)
            text.set_text(" ".join(original_message.splitlines()).strip() or "(empty)")
            text.set_tooltip_text(original_message or "(empty)")
            original_row.message_label = text
            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            info.pack_start(heading, False, False, 0)
            info.pack_start(text, False, False, 0)
            edit = Gtk.Button(label="Edit")
            edit.set_tooltip_text("Edit the original message in Current recovery (Enter / Space)")
            edit.get_accessible().set_name("Edit original message")
            edit.set_sensitive(editable)
            edit.connect("clicked", self._edit_original_message)
            original_row.edit_button = edit
            content.pack_start(info, True, True, 0)
            content.pack_end(edit, False, False, 0)
            original_row.add(content)
            # The list can opt out of ``show_all`` while it is empty, so rows
            # added later must explicitly reveal their complete subtree.
            original_row.show_all()
            self.followup_list.add(original_row)
        display_ids = [i.id for i in items if i.status != "sent"]
        if original_message is not None:
            display_ids.insert(0, "original_message")
        for item in items:
            item_row = build_followup_item_row(
                item,
                target=target,
                queued_ids=queued_ids,
                editable=editable,
                colors=colors,
                wrapped_fn=wrapped,
                on_move=self._move_followup,
                on_push=self._push_followup_now,
                on_retry=self._retry_followup,
                on_edit=self._edit_followup,
                on_stop_tracking=self._stop_tracking_followup,
                on_delete=self._delete_followup,
                display_ids=display_ids,
            )
            self.followup_list.add(item_row)
            self.followup_item_rows[item.id] = item_row

        self.followup_empty_label.set_visible(not items)
        self.followup_list_scroller.set_visible(bool(items))
        self.followup_resize_handle.set_visible(bool(items))
        if items and not self.followup_list_user_sized:
            self._schedule_followup_fit()
        has_finished = any(i.status in {"sent", "failed"} for i in items)
        self.followup_clear_button.set_visible(editable and has_finished)

        # Configure composer options for the selected provider.
        prev_updating = self.updating
        self.updating = True
        try:
            wanted_kinds, wanted_triggers = followup_composer_options(cap.supports_goal)
            current_kind = self.followup_kind.get_active_id() or "message"
            existing_kinds = [row[1] for row in self.followup_kind.get_model()]
            if existing_kinds != [k for k, _ in wanted_kinds]:
                self.followup_kind.remove_all()
                for k_id, k_label in wanted_kinds:
                    self.followup_kind.append(k_id, k_label)
            self.followup_kind.set_active_id(current_kind if any(k == current_kind for k, _ in wanted_kinds) else "message")

            current_trigger = self.followup_trigger.get_active_id() or "after_turn"
            existing_triggers = [row[1] for row in self.followup_trigger.get_model()]
            if existing_triggers != [t_id for t_id, _ in wanted_triggers]:
                self.followup_trigger.remove_all()
                for t_id, t_label in wanted_triggers:
                    self.followup_trigger.append(t_id, t_label)
            self.followup_trigger.set_active_id(
                current_trigger if any(t_id == current_trigger for t_id, _ in wanted_triggers) else "after_turn"
            )
        finally:
            self.updating = prev_updating

        self._sync_followup_native_toggle(target)
        can_compose = editable and cap.supported
        self.followup_composer.set_sensitive(can_compose)
        self.followup_text.set_editable(can_compose)
        self.followup_text.set_cursor_visible(can_compose)
        ft_ctx = self.followup_text.get_style_context()
        if can_compose:
            ft_ctx.remove_class("inherited-message")
        else:
            ft_ctx.add_class("inherited-message")
        editing = self.editing_followup_id is not None and can_compose
        self.followup_add_button.set_label("Save edit" if editing else "Add to queue")
        self.followup_add_button.set_image(Gtk.Image.new_from_icon_name(
            "document-save-symbolic" if editing else "list-add-symbolic", Gtk.IconSize.BUTTON
        ))
        self.followup_cancel_edit_button.set_visible(editing)
        self._set_followup_feedback(self._followup_feedback_text, self._followup_feedback_level)

    def _sync_followup_native_toggle(self, target=None):
        if target is None:
            target = self.picker.selected.get(self.selected_key)
        cap = provider_queue_capability(target)
        kind = self.followup_kind.get_active_id() or "message"
        trigger = self.followup_trigger.get_active_id() or "after_turn"
        show_native = bool(cap.native_messages and kind == "message" and trigger == "after_turn")
        self.followup_native.set_visible(show_native)

    def _followup_kind_changed(self, *_):
        if self.updating:
            return
        if self.followup_kind.get_active_id() == "goal":
            self.followup_trigger.set_active_id("after_goal")
        self._sync_followup_native_toggle()

    def _followup_options_changed(self, *_):
        if self.updating:
            return
        self._sync_followup_native_toggle()

    def _followup_text_keypress(self, _widget, event):
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and (event.state & Gdk.ModifierType.CONTROL_MASK):
            self._save_followup()
            return True
        if event.keyval == Gdk.KEY_Escape and self.editing_followup_id is not None:
            self._cancel_followup_edit()
            return True
        return False

    def _save_followup(self, *_):
        target = self.picker.selected.get(self.selected_key)
        if target is None:
            return
        text = self.followup_text_buffer.get_text(*self.followup_text_buffer.get_bounds(), True)
        kind = self.followup_kind.get_active_id() or "message"
        trigger = self.followup_trigger.get_active_id() or "after_turn"
        mode = "native" if (self.followup_native.get_visible() and self.followup_native.get_active()) else "watched"
        try:
            if self.editing_followup_id is not None:
                update_followup(self.editing_followup_id, target, kind=kind, text=text, trigger=trigger, delivery_mode=mode)
                self.editing_followup_id = None
                self._set_followup_feedback("Queued item updated.", "success")
            else:
                add_followup(target, kind=kind, text=text, trigger=trigger, delivery_mode=mode)
                self._set_followup_feedback("Added to this chat's follow-up queue.", "success")
            self.followup_text_buffer.set_text("")
            self.picker._followups_changed()
        except Exception as exc:
            self._set_followup_feedback(str(exc), "error")

    def _edit_followup(self, item_id):
        target = self.picker.selected.get(self.selected_key)
        if target is None:
            return
        item = next((i for i in list_followups(target.key) if i.id == item_id), None)
        if item is None:
            return
        self.editing_followup_id = item.id
        self.updating = True
        try:
            self.followup_kind.set_active_id(item.kind)
            self.followup_trigger.set_active_id(item.trigger)
            self.followup_native.set_active(item.delivery_mode == "native")
            self.followup_text_buffer.set_text(item.text)
        finally:
            self.updating = False
        self._set_followup_feedback("Editing queued item — click Save edit (Ctrl+Enter) or Cancel edit (Esc).", "normal")
        self.render()
        self.followup_text.grab_focus()

    def _cancel_followup_edit(self, *_):
        self.editing_followup_id = None
        self.followup_text_buffer.set_text("")
        self._set_followup_feedback("")
        self.render()

    def _move_followup(self, item_id, delta):
        try:
            if move_followup(item_id, delta):
                self._set_followup_feedback("")
                self.picker._followups_changed()
        except Exception as exc:
            self._set_followup_feedback(str(exc), "error")

    def _confirm_stop_tracking(self, item) -> bool:
        dialog = StopTrackingDialog(self, item)
        try:
            return dialog.run() == Gtk.ResponseType.OK
        finally:
            dialog.destroy()

    def confirm_target_queue_removal(self, target, items) -> bool:
        dialog = StopTrackingDialog(self, items[0], target_title=target.title, item_count=len(items))
        try:
            return dialog.run() == Gtk.ResponseType.OK
        finally:
            dialog.destroy()

    def _delete_followup(self, item_id):
        try:
            if delete_followup(item_id):
                if self.editing_followup_id == item_id:
                    self.editing_followup_id = None
                    self.followup_text_buffer.set_text("")
                self._set_followup_feedback("")
                self.picker._followups_changed()
                return
            current = get_followup(item_id)
            if current is not None and current.status in STOP_TRACKING_STATUSES:
                self._set_followup_feedback(
                    "Use Stop tracking and confirm before removing an item that is in Codex or unconfirmed.",
                    "warning",
                )
            self.picker._followups_changed()
        except Exception as exc:
            self._set_followup_feedback(str(exc), "error")

    def _stop_tracking_followup(self, item_id):
        try:
            item = get_followup(item_id)
            if item is None:
                self.picker._followups_changed()
                return
            if item.status == "dispatching":
                self._set_followup_feedback(
                    "This queued item is currently being sent; wait for delivery to finish.",
                    "error",
                )
                self.picker._followups_changed()
                return
            if item.status not in STOP_TRACKING_STATUSES:
                self.picker._followups_changed()
                return
            if not self._confirm_stop_tracking(item):
                return
            if stop_tracking_followup(item_id):
                if self.editing_followup_id == item_id:
                    self.editing_followup_id = None
                    self.followup_text_buffer.set_text("")
                msg = stop_tracking_feedback_message(item.status)
                self._set_followup_feedback(msg, "warning")
                self.picker._followups_changed()
                return
            current = get_followup(item_id)
            if current is not None and current.status == "dispatching":
                self._set_followup_feedback(
                    "This queued item is currently being sent; wait for delivery to finish.",
                    "error",
                )
            self.picker._followups_changed()
        except Exception as exc:
            self._set_followup_feedback(str(exc), "error")

    def _retry_followup(self, item_id):
        try:
            requeue_followup(item_id)
            self._set_followup_feedback("Item returned to Queued.", "success")
            self.picker._followups_changed()
        except Exception as exc:
            self._set_followup_feedback(str(exc), "error")

    def _clear_finished_followups(self, *_):
        target = self.picker.selected.get(self.selected_key)
        if target is None:
            return
        try:
            removed = clear_finished(target.key)
            if removed:
                self._set_followup_feedback(f"Cleared {removed} finished item(s).", "normal")
                self.picker._followups_changed()
        except Exception as exc:
            self._set_followup_feedback(str(exc), "error")

    def _push_followup_now(self, item_id):
        target = self.picker.selected.get(self.selected_key)
        if target is None:
            return
        item = next((i for i in list_followups(target.key) if i.id == item_id), None)
        if item is None:
            return
        self._set_followup_feedback("Checking Codex live status and pushing to native queue…", "normal")

        def job():
            return push_codex_native_queue(target, item, source="manual", require_active=True)

        def done(outcome):
            level = followup_outcome_level(outcome.status)
            self._set_followup_feedback(outcome.detail, level)
            self.picker._message(f"{target.title}: {outcome.detail}", level, provider=target.provider)
            self.picker._followups_changed()

        self.picker._work(job, done, provider=target.provider)
