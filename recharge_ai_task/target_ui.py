"""GTK target picker; discovery and delivery run outside the UI thread."""
from __future__ import annotations

from dataclasses import replace

import threading
import subprocess
import sys
import time
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

from .brand_ui import ProjectLogo
from .table_layout import TableLayout
from .wrapping_button import WrappingButton
from .transfer_arrow import TransferArrow
from .window_layout import WindowLayout
from .theme_ui import apply_color_theme, install_readability
from .resizable_editor import ResizableEditor
from .recipient_ui import RecipientPanel
from .provider_ui import ProviderButtons
from .provider_monitor import provider_status
from .provider_monitor_ui import QuotaSummary, ProviderMonitor, update_selectable_markup
from .delivery_policy import invalid_messages, clear_consumed_custom_prompts
from .delivery_recovery import recovery_status, unresolved_deliveries, unresolved_delivery
from .config import AppConfig, config_path, PROVIDER_LABELS, PROVIDERS, TERMINAL_PROVIDERS
from .quota import discover_codex, fetch_quota, quota_from_snapshot
from .claude import fetch_claude_quota
from .muse import fetch_muse_quota
from .antigravity import fetch_antigravity_quota
from . import tray_control
from .target_delivery import open_target, send_signals
from .targets import Target
from .providers import discover_all_targets as discover_targets, check_providers, installation_details
from .status_display import overview_status_level, status_colors, status_tooltip, watch_check_summary, send_schedule_summary
from .status_log import StatusLog
from .status_help import StatusInfoButton, status_markup
from .status_display import draw_target_border
from .activity import target_label
from .branding import asset_path, set_window_icon
from .storage.revisions import RevisionTracker
from .ui_worker import StorageWorker, load_target_storage_snapshot
from .target_ui_helpers import (
    build_monitoring_css,
    evaluate_custom_message_status,
    followup_outcome_level,
    format_inventory_status,
    format_runtime_status,
    format_selection_summary,
    format_target_row_values,
    format_target_tooltip,
    goal_row_available,
    provider_display_name,
    set_overview_label,
    status_cell_presentation,
    summarize_followups,
    target_goal_toggle_allowed,
    target_matches_filter,
    target_signature,
    target_title_markup,
    wrap_button_label,
)


class TargetPicker(Gtk.Window):
    def __init__(self, *, quit_on_close=True, quit_app=None):
        self.quit_on_close = quit_on_close
        self.quit_app = quit_app
        super().__init__(title="Recharge AI-task")
        set_window_icon(self)
        install_readability(self)
        self.set_default_size(1440, 980)
        self.config = AppConfig.load()
        self.set_title("Recharge AI-task")
        self.active_providers = ()
        self.installed_providers = ()
        self.quotas = {}
        self.quota_errors = {}
        self.quota_checked = {}
        self.provider_notices = {}
        self.provider_details = {provider: 'Checking executable and version…' for provider in PROVIDERS}
        self.installation_busy = False
        self.installation_generation = 0
        self.inventory_seen = False
        self.provider_check_busy = False
        apply_color_theme(self.config.color_theme)
        self.window_layout = WindowLayout(self, version=3)
        self.preferences = {t.key: t for t in self.config.all_targets()}
        self.selected = {t.key: t for t in self.config.chosen_targets()}
        self.targets = dict(self.selected)
        self.busy = False
        self.closed = False
        self._manual_goal_continuations = []
        self._message_edit_timer = 0
        self._message_reload_pending = False
        self.runtime = None
        self.runtime_busy = False
        self.activity_busy = False
        self.activity_cursor = 0
        self.log_cleared_at = 0
        self.activity_error = ""
        self.quota_busy = False
        self.discovery_busy = False
        self.quota = None
        self.quota_error = ""
        self.quota_updated = None
        self.quota_timer = None
        self.quota_interval = max(1, self.config.poll_seconds)
        self.autosave_error = ""
        self.apply_error = ""
        self.apply_revision = 0
        self._apply_notice = ""
        self._save_notice = ""
        self._runtime_notice = None
        self._watch_border_on = None
        self._inventory_notice = ""
        self._quota_notice = ""
        self._followup_counts = {}
        self._followup_issues = {}
        self._once_states = {}
        self._storage_revisions = RevisionTracker()
        self._activity_revisions = RevisionTracker()
        self._target_snapshot_generation = 0
        self._applied_storage_generation = 0
        self.storage_worker = StorageWorker()
        self.saved_signature = self._signature(self.config.targets(), self.config.continue_prompt) if config_path().exists() else None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_border_width(14)
        self.add(box)
        self.watch_label = Gtk.Label(label="Checking…", xalign=1)
        self.watch_label.get_accessible().set_name("Monitoring status")
        self.monitoring_heading = Gtk.Label(label="Monitoring", xalign=0)
        monitoring_header = Gtk.Box(spacing=12)
        monitoring_header.pack_start(self.monitoring_heading, True, True, 0)
        monitoring_header.pack_end(self.watch_label, False, False, 0)
        self.quota_label = QuotaSummary()
        self.watch_button = Gtk.Button(label="Start Desktop watch")
        self.watch_button.connect("clicked", self.toggle_watch)
        self.watch_button.set_sensitive(False)
        self._updating_pause_controls = False
        self.pause_all_button = Gtk.Button(label="Pause all")
        self.pause_all_button.set_always_show_image(True)
        self.pause_all_button.connect("clicked", self.toggle_pause_all)
        self.provider_pause_menu_button = Gtk.MenuButton()
        self.provider_pause_menu_button.set_halign(Gtk.Align.START)
        pause_menu_box = Gtk.Box(spacing=4)
        self.provider_pause_menu_icon = Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.BUTTON)
        self.provider_pause_menu_label = Gtk.Label(label="Pause providers...")
        pause_menu_box.pack_start(self.provider_pause_menu_icon, False, False, 0)
        pause_menu_box.pack_start(self.provider_pause_menu_label, False, False, 0)
        self.provider_pause_menu_button.add(pause_menu_box)
        self.provider_pause_popover = Gtk.Popover.new(self.provider_pause_menu_button)
        popover_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin=8)
        popover_heading = Gtk.Label(xalign=0)
        popover_heading.set_markup("<b>Pause automatic deliveries by provider</b>")
        popover_box.pack_start(popover_heading, False, False, 0)
        self.provider_pause_buttons = {}
        for provider in PROVIDERS:
            btn = Gtk.ToggleButton(label=PROVIDER_LABELS.get(provider, provider))
            btn.set_image(Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.BUTTON))
            btn.set_always_show_image(True)
            btn.set_halign(Gtk.Align.FILL)
            btn.connect("toggled", self._provider_pause_toggled, provider)
            popover_box.pack_start(btn, False, False, 0)
            self.provider_pause_buttons[provider] = btn
        popover_box.show_all()
        self.provider_pause_popover.add(popover_box)
        self.provider_pause_menu_button.set_popover(self.provider_pause_popover)
        watch_row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        watch_row.set_valign(Gtk.Align.START)
        self.watch_label.set_halign(Gtk.Align.START)
        watch_row.pack_start(self.watch_button, False, False, 0)
        pause_row = Gtk.Box(spacing=6)
        pause_row.pack_start(self.pause_all_button, True, True, 0)
        pause_row.pack_start(self.provider_pause_menu_button, False, False, 0)
        watch_row.pack_start(pause_row, False, False, 0)
        self._sync_pause_controls(self.config)
        overview = Gtk.Box(spacing=10)
        self.monitoring_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        def card(title, content, *, expand=True):
            frame = Gtk.Frame()
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=10)
            if title is not None:
                body.pack_start(Gtk.Label(label=title, xalign=0) if isinstance(title, str) else title, False, False, 0)
            body.pack_start(content, True, True, 0)
            frame.add(body)
            overview.pack_start(frame, expand, expand, 0)
            return frame

        self.monitoring_card = card(monitoring_header, watch_row, expand=False)
        overview.remove(self.monitoring_card)
        self.monitoring_column.pack_start(self.monitoring_card, False, False, 0)
        overview.pack_start(self.monitoring_column, False, False, 0)
        self.monitoring_css = Gtk.CssProvider()
        self.monitoring_palette = None
        self.monitoring_card.get_style_context().add_provider_for_screen(self.get_screen(), self.monitoring_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.monitoring_card.get_style_context().add_class("monitoring-card")
        self.monitoring_card.connect("style-updated", self._recolor_monitoring)
        self.connect("destroy", lambda *_: Gtk.StyleContext.remove_provider_for_screen(self.get_screen(), self.monitoring_css))
        self._recolor_monitoring()
        self.monitoring_card.set_size_request(260, -1)
        self.monitoring_card.set_valign(Gtk.Align.START)
        self.next_check_label = Gtk.Label(label="Checking…", xalign=0)
        self.next_check_detail = Gtk.Label(xalign=0)
        self.next_check_detail.set_line_wrap(True)
        self.next_check_detail.set_max_width_chars(32)
        self.send_time_label = Gtk.Label(xalign=0)
        self.send_countdown_label = Gtk.Label(xalign=0)
        self.send_actions_label = Gtk.Label(xalign=0)
        for label in (self.send_time_label, self.send_countdown_label, self.send_actions_label):
            label.set_line_wrap(True)
            label.set_max_width_chars(30)
        self.quota_heading = Gtk.Label(label="All providers · earliest check", xalign=0)
        checks = Gtk.Grid(column_spacing=12, row_spacing=1)
        for row, (left, right) in enumerate(((self.quota_heading, self.send_time_label),
                                           (self.next_check_label, self.send_countdown_label),
                                           (self.next_check_detail, self.send_actions_label))):
            for column, label in ((0, left), (2, right)):
                label.set_line_wrap(False)
                label.set_single_line_mode(True)
                label.set_ellipsize(Pango.EllipsizeMode.END)
                label.get_style_context().add_class("overview-compact")
                label.set_valign(Gtk.Align.START)
                label.set_hexpand(True)
                checks.attach(label, column, row, 1, 1)
        checks.attach(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), 1, 0, 1, 3)
        checks.set_tooltip_text("All providers: earliest check/recovery forecast and combined maximum action counts. Provider tabs show independent schedules.")
        summary = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=6)
        summary.pack_start(checks, False, False, 0)
        summary.pack_start(self.quota_label, False, False, 0)
        self.monitor_tabs = ProviderMonitor(summary)
        self.providers_button = Gtk.Button(label="Check providers")
        self.providers_button.set_tooltip_text("Check provider installations, executable versions, chats and statuses, and refresh supported quotas. Does not start monitoring or send signals (Ctrl+Alt+R)")
        self.providers_button.set_image(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON))
        self.providers_button.set_always_show_image(True)
        self.providers_button.connect("clicked", self.refresh_providers)
        self.monitor_tabs.set_action_widget(self.providers_button, Gtk.PackType.END)
        self.providers_button.show_all()
        self.quota_scroller = self.monitor_tabs.get_nth_page(0)
        self.quota_card = card(None, self.monitor_tabs)
        self.quota_button = Gtk.Button(label="Check quota now")
        self.quota_button.connect("clicked", self.refresh_quota)
        self.settings_button = Gtk.Button(label="Settings…")
        self.settings_button.connect("clicked", self.settings)
        self.quit_button = Gtk.Button(label="Quit Recharge")
        self.quit_button.set_tooltip_text("Quit Recharge completely, including the tray and monitoring")
        self.quit_button.connect("clicked", self._quit_app)
        self.quota_button.set_halign(Gtk.Align.START)
        self.timeline_button = Gtk.Button(label="Timeline")
        self.timeline_button.set_image(Gtk.Image.new_from_icon_name("document-open-recent-symbolic", Gtk.IconSize.BUTTON))
        self.timeline_button.set_always_show_image(True)
        self.timeline_button.set_tooltip_text("Show upcoming operations timeline (Ctrl+Shift+T)")
        self.timeline_button.connect("clicked", self.open_timeline)
        self.timeline_button.set_halign(Gtk.Align.FILL)
        self.history_button = Gtk.Button(label="History")
        self.history_button.set_image(Gtk.Image.new_from_icon_name("view-list-symbolic", Gtk.IconSize.BUTTON))
        self.history_button.set_always_show_image(True)
        self.history_button.set_tooltip_text("Show global execution history (Ctrl+Shift+H)")
        self.history_button.connect("clicked", self.open_history)
        self.history_button.set_halign(Gtk.Align.FILL)
        self.compatibility_button = Gtk.Button(label="Providers")
        self.compatibility_button.set_image(Gtk.Image.new_from_icon_name("dialog-information-symbolic", Gtk.IconSize.BUTTON))
        self.compatibility_button.set_always_show_image(True)
        self.compatibility_button.set_tooltip_text("Show provider compatibility matrix (Ctrl+Shift+D)")
        self.compatibility_button.connect("clicked", self.open_compatibility)
        self.compatibility_button.set_halign(Gtk.Align.FILL)
        self.monitoring_column.pack_start(self.quota_button, False, False, 0)
        dashboard_row = Gtk.Box(spacing=12)
        dashboard_row.pack_start(overview, True, True, 0)
        self.logo = Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_scale(
            str(asset_path("logo-lockup.png")), 64, 64, True))
        self.logo.get_accessible().set_name("Recharge AI-task logo")
        self.logo_link = ProjectLogo(self.logo)
        self.logo_link.set_valign(Gtk.Align.START)
        self.brand_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.brand_area.set_valign(Gtk.Align.START)
        self.brand_area.pack_start(self.logo_link, False, False, 0)
        self.brand_area.pack_start(self.settings_button, False, False, 0)
        self.brand_area.pack_start(self.quit_button, False, False, 0)
        views_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        views_column.set_valign(Gtk.Align.START)
        views_column.pack_start(self.compatibility_button, False, False, 0)
        self.views_column = views_column

        dashboard_row.pack_end(self.brand_area, False, False, 0)
        dashboard_row.pack_end(views_column, False, False, 0)
        self.selection_help = Gtk.Label(xalign=0)
        self.selection_help.set_markup("<small><b>Automatic quota recovery</b> · Choose Send message, Resume goal, or both for each target. "
            "Choices and message text save automatically for future quota recovery. Editing them sends nothing now.</small>")
        self.selection_help.set_line_wrap(True)
        self.selection_help.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.selection_help.set_width_chars(1)
        self.selection_help.set_max_width_chars(32)
        self.monitoring_column.pack_start(self.selection_help, False, False, 0)

        self.search = Gtk.SearchEntry(placeholder_text="Search title, status, ID, project, process, or link…")
        self.search.connect("search-changed", lambda _: self.filtered.refilter())
        search_row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        filter_toolbar = Gtk.Box(spacing=10)
        self.filter_toolbar = filter_toolbar
        self.search_row = search_row
        self._compact_filter_layout = False
        self._filter_layout_pending = False
        search_row.pack_start(filter_toolbar, False, False, 0)
        self.provider_filter = ProviderButtons(active=self.config.chat_provider_filter,
            purpose="")
        filter_box = Gtk.Box(spacing=6, margin=4)
        self.filter_box = filter_box
        self.provider_scroll = None
        filter_label = Gtk.Label.new_with_mnemonic("_Provider:")
        filter_label.set_mnemonic_widget(self.provider_filter.buttons[self.provider_filter.get_active_id()])
        filter_box.pack_start(filter_label, False, False, 0)
        filter_box.pack_start(self.provider_filter, False, False, 0)
        filter_frame = Gtk.Frame()
        filter_frame.add(filter_box)
        filter_toolbar.pack_start(filter_frame, False, False, 0)
        search_row.pack_start(self.search, True, True, 0)
        self.technical_toggle = Gtk.CheckButton(label="Show technical\ncolumns")
        self.technical_toggle.set_tooltip_text("Show paths, target kind, availability, IDs, process and routing details. Search includes these fields in either view.")
        self.technical_toggle.set_active(self.config.show_technical_columns)
        self.technical_toggle.connect("toggled", self.toggle_technical_columns)
        filter_toolbar.pack_end(self.technical_toggle, False, False, 0)
        box.pack_start(search_row, False, False, 0)
        self.store = Gtk.ListStore(bool, str, str, str, str, str, str, str, str, str, str, str, bool, str, str, float, str, str, bool)
        self.filtered = self.store.filter_new()
        self.filtered.set_visible_func(self._visible)
        self.provider_filter.connect("changed", self._provider_filter_changed)
        self.provider_filter.connect("changed", self._schedule_active_provider_scroll)
        self.table = Gtk.TreeView(model=self.filtered)
        self._selection_pending = False
        self.table.get_selection().connect("changed", self._queue_selection_sync)
        self.table.connect("cursor-changed", self._queue_selection_sync)
        self.table.connect("row-activated", self._add_recipient)
        density_css = Gtk.CssProvider()
        density_css.load_from_data(b"""
            .target-table { -GtkTreeView-horizontal-separator: 2; -GtkTreeView-vertical-separator: 2; }
            .target-table header button { padding: 3px 4px; min-width: 0; }
        """)
        self.table.get_style_context().add_class("target-table")
        self.table.get_style_context().add_provider(density_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.table.connect_after("draw", self._draw_recipient_divider)
        self.table.connect_after("draw", self._draw_target_borders)
        self.table.set_has_tooltip(True)
        self.table.connect("query-tooltip", self._tooltip)
        self.table_layout = TableLayout(self.table, self.store, self.config.table_layout, self._message, default_sort="last_active_at", leading_column="provider", selected_columns=(18,))
        for label, index, action in (("Send message", 0, "send_prompt"), ("Resume goal", 12, "send_goal")):
            checkbox = Gtk.CellRendererToggle()
            checkbox.connect("toggled", self._toggle, action)
            column = Gtk.TreeViewColumn(label, checkbox, active=index)
            header = Gtk.Label(label=label)
            header.set_tooltip_text("Send the message below. When both actions are selected, native Goal activation is verified first."
                if action == "send_prompt" else
                "Resume the native goal without a message. Automatic recovery respects intentional pauses; Send now may resume a paused goal. Window targets cannot identify a fixed goal.")
            header.show()
            column.set_widget(header)
            column.set_cell_data_func(checkbox, self._action_cell, index)
            if action == "send_goal":
                unavailable = Gtk.CellRendererText()
                unavailable.set_property("xalign", 0.5)
                column.pack_start(unavailable, True)
                column.set_cell_data_func(unavailable, self._goal_unavailable_cell, None)
            self.table.append_column(column)
            self.table_layout.register(action, column, index, 95)
        columns = [("Provider", 16, 90), ("Title", 1, 230), ("Last active", 14, 155), ("Message status", 10, 125), ("Goal status", 11, 105),
                   ("Project", 13, 130), ("Project path", 8, 300), ("Kind", 2, 80), ("Availability", 3, 160), ("ID", 4, 295),
                   ("PID", 5, 95), ("Instance", 6, 260), ("Deep link", 7, 400),
                   ("Desktop client", 9, 300)]
        self.technical_columns = []
        self.status_info = {}
        column_keys = {1: "title", 2: "kind", 3: "availability", 4: "id", 5: "pid",
                       6: "instance", 7: "deeplink", 8: "cwd", 9: "owner_id",
                       10: "task_status", 11: "goal_status", 13: "project_name", 14: "last_active_at", 16: "provider"}
        for name, index, width in columns:
            renderer = Gtk.CellRendererText()
            column = Gtk.TreeViewColumn(name, renderer, text=index)
            column.set_cell_data_func(renderer, self._chat_cell, index)
            if index in (10, 11):
                header = Gtk.Box(spacing=5)
                header.pack_start(Gtk.Label(label=name), False, False, 0)
                info = StatusInfoButton(goal=index == 11)
                self.status_info[index] = info
                header.pack_start(info,False,False,0)
                header.set_tooltip_text(info.get_tooltip_text())
                header.show_all()
                column.set_widget(header)
            column.set_resizable(True)
            column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
            column.set_fixed_width(width)
            if index == 1:
                self.title_column = column
            if index not in (1, 10, 11, 13, 14, 16):
                self.technical_columns.append(column)
                column.set_visible(self.config.show_technical_columns)
            self.table.append_column(column)
            self.table_layout.register(column_keys[index], column, index, width, renderer,
                                       sort_index=15 if index == 14 else None)
            if index == 14:
                column.get_widget().set_tooltip_text("Last chat update recorded by its provider, shown in local time. Refreshes every 15 seconds; unavailable timestamps stay Unknown.")
        for index,info in self.status_info.items():
            info.bind_column(self.table_layout.columns["goal_status" if index==11 else "task_status"][0])
        self.table_layout.restore()
        self.table.connect("columns-changed", self._first_column_padding)
        for column in self.table.get_columns():
            column.connect("notify::visible", self._first_column_padding)
        self._first_column_padding()
        if (self.config.table_layout or {}).get("leading_column") != "provider":
            self.table.move_column_after(self.table_layout.columns["project_name"][0], self.table_layout.columns["provider"][0])
        self._provider_column_visibility()
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(80)
        scroller.add(self.table)
        box.pack_start(scroller, True, True, 0)
        self.inventory_status = Gtk.Label(label="Discovering targets…", xalign=0)
        self.inventory_status.set_line_wrap(True)
        self.inventory_status.set_tooltip_text("Chat statuses refresh every 15 seconds. Send message sends only the message; Resume goal resumes without a prompt. Resume goal is available for chat IDs. Message status shows current turn activity when the provider exposes it. Goal status also uses saved Goal state. Windows do not identify a fixed chat. Unavailable means the state could not be read.")
        self.buttons = []
        self.list_toolbar = Gtk.Box(spacing=4)
        self.list_toolbar.get_style_context().add_class("list-toolbar")
        self.refresh_button = WrappingButton(label="Check chats and statuses")
        self.refresh_button.connect("clicked", self.refresh)
        self.copy_button = WrappingButton(label="Copy link / ID")
        self.copy_button.connect("clicked", self.copy_row)
        self.list_toolbar.pack_start(self.refresh_button, False, False, 0)
        self.new_chat_button = WrappingButton(label="New chat…")
        self.new_chat_button.set_image(Gtk.Image.new_from_icon_name("list-add-symbolic", Gtk.IconSize.BUTTON))
        self.new_chat_button.set_always_show_image(True)
        self.new_chat_button.set_tooltip_text("Start a fresh chat with a message, native Goal, or both in any project and provider (Ctrl+N)")
        self.new_chat_button.connect("clicked", self.new_chat)
        self.list_toolbar.pack_start(self.new_chat_button, False, False, 0)
        self.new_ping_button = WrappingButton(label="New ping…")
        self.new_ping_button.set_image(Gtk.Image.new_from_icon_name("alarm-symbolic", Gtk.IconSize.BUTTON))
        self.new_ping_button.set_always_show_image(True)
        self.new_ping_button.set_tooltip_text("Schedule a lightweight quota ping to start a provider's 5-hour or weekly limit timer (Ctrl+P)")
        self.new_ping_button.connect("clicked", self.new_ping)
        self.list_toolbar.pack_start(self.new_ping_button, False, False, 0)
        self.toolbar_spacer = Gtk.Box()
        self.list_toolbar.pack_start(self.toolbar_spacer, True, True, 0)
        self.list_toolbar.pack_start(self.copy_button, False, False, 0)
        self.open_button = WrappingButton(label="Open selected row")
        self.open_button.connect("clicked", self.open_row)
        self.open_button.set_tooltip_text("Open the selected chat in its registered app; this can launch Codex desktop if it is closed. Wait for it to load, then refresh chats/statuses (Space / Enter)")
        self.list_toolbar.pack_start(self.open_button, False, False, 0)
        for button in (self.refresh_button, self.new_chat_button, self.new_ping_button, self.copy_button, self.open_button):
            button.set_valign(Gtk.Align.CENTER)
        self.buttons.extend((self.refresh_button, self.new_chat_button, self.new_ping_button, self.copy_button, self.open_button))
        box.pack_start(self.list_toolbar, False, False, 0)
        prompt = Gtk.Box(spacing=8)
        prompt_label = Gtk.Label(label="Default message:", valign=Gtk.Align.START)
        prompt_label.set_margin_top(6)
        self.prompt_actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.prompt_actions.set_size_request(118, -1)
        self.prompt_actions.pack_start(prompt_label, False, False, 0)
        self.default_group = Gtk.Box(spacing=8, valign=Gtk.Align.START)
        self.default_group.pack_start(self.prompt_actions, False, False, 0)
        prompt.pack_start(self.default_group, True, True, 0)
        self.signal = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.signal.set_tooltip_text("Used for Send message targets. Resume goal alone does not send this message.")
        self.signal.set_left_margin(8)
        self.signal.set_right_margin(8)
        self.signal.set_top_margin(6)
        self.signal.set_bottom_margin(6)
        self.signal_buffer = self.signal.get_buffer()
        self.signal_buffer.set_text(self.config.continue_prompt)
        self.prompt_scroller = Gtk.ScrolledWindow()
        self.prompt_scroller.set_shadow_type(Gtk.ShadowType.IN)
        self.prompt_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.prompt_scroller.set_size_request(100, 36)
        self.prompt_scroller.add(self.signal)
        self.default_editor = self.window_layout.region("default_message", ResizableEditor(self.prompt_scroller, height=56))
        if self.default_editor.editor_size()[1] == 90:
            self.default_editor.restore_size(self.default_editor.editor_size()[0], 56)
        self.default_group.pack_start(self.default_editor, True, True, 0)
        box.pack_start(prompt, False, False, 0)
        self.signal_buffer.connect("changed", self._default_message_changed)
        self._manual_goal_settings_signature = self._manual_goal_settings()
        self.summary = Gtk.Label(xalign=0)
        self.summary.set_line_wrap(True)
        self.summary.set_max_width_chars(80)
        self.send_row = Gtk.Box(spacing=8)
        self.send_row.pack_start(self.summary, True, True, 0)
        self.review_delivery_button = Gtk.Button(label="Review delivery")
        self.review_delivery_button.set_no_show_all(True)
        self.review_delivery_button.set_tooltip_text(
            "Inspect and explicitly resolve an uncertain delivery; this does not resend or reset quota counts."
        )
        self.review_delivery_button.connect("clicked", self._review_selected_delivery)
        self.send_row.pack_start(self.review_delivery_button, False, False, 0)
        self.send_button = WrappingButton(label="Send now", valign=Gtk.Align.END)
        self.send_button.set_tooltip_text("Send now acts immediately, even with monitoring off, and may resume paused goals. If both actions are selected, Goal is attempted first; the message is then attempted even if Goal fails or is unconfirmed. Each action has its own allowance.")
        self.send_button.connect("clicked", self.send)
        self.buttons.append(self.send_button)
        box.pack_start(self.send_row, False, False, 0)
        self.status = StatusLog()
        box.pack_start(self.status, False, False, 0)
        # Each scrolling list and multiline editor gets a draggable boundary.
        self.list_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for widget, expand in ((search_row, False), (scroller, True), (self.inventory_status, False), (self.list_toolbar, False)):
            if widget.get_parent() is box:
                box.remove(widget)
            self.list_area.pack_start(widget, expand, expand, 0)
        self.message_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.compose_group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin=4)
        for widget in (prompt, self.send_row):
            box.remove(widget)
            self.compose_group.pack_start(widget, False, False, 0)
        self.compose_frame = Gtk.Frame()
        self.compose_frame.get_accessible().set_name("Default message and Send now")
        self.compose_frame.add(self.compose_group)
        self.message_area.pack_start(self.compose_frame, False, False, 0)
        box.remove(self.status)
        self.status.set_size_request(100, 36)
        self.log_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.log_header = Gtk.Box(spacing=6)
        self.log_title = Gtk.Label(label="Program log", xalign=0)
        self.log_title.set_markup("<b>Program log</b>")
        self.log_header.pack_start(self.log_title, False, False, 0)
        self.history_button.set_halign(Gtk.Align.CENTER)
        history_left = Gtk.Box()
        history_right = Gtk.Box()
        self.history_spacers = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self.history_spacers.add_widget(history_left)
        self.history_spacers.add_widget(history_right)
        self.log_header.pack_start(history_left, True, True, 0)
        history_buttons = Gtk.Box(spacing=6)
        history_buttons.pack_start(self.history_button, False, False, 0)
        history_buttons.pack_start(self.timeline_button, False, False, 0)
        self.log_header.pack_start(history_buttons, False, False, 0)
        self.log_header.pack_start(history_right, True, True, 0)
        self.save_log_button = Gtk.Button.new_from_icon_name("document-save-symbolic", Gtk.IconSize.BUTTON)
        self.save_log_button.set_label("Save log…")
        self.save_log_button.set_always_show_image(True)
        self.save_log_button.set_tooltip_text("Save the displayed program log to a text file (Enter / Space)")
        self.save_log_button.connect("clicked", self.save_log)
        self.clear_log_button = Gtk.Button.new_from_icon_name("edit-clear-all-symbolic", Gtk.IconSize.BUTTON)
        self.clear_log_button.set_label("Clear log")
        self.clear_log_button.set_always_show_image(True)
        self.clear_log_button.set_tooltip_text("Clear this window's log; stored delivery history and counts are retained (Enter / Space)")
        self.clear_log_button.connect("clicked", self.clear_log)
        for widget in (self.save_log_button, self.clear_log_button):
            self.log_header.pack_start(widget, False, False, 0)
        self.log_area.pack_start(self.log_header, False, False, 0)
        self.log_area.pack_start(self.status, True, True, 0)
        self.message_area.pack_start(self.log_area, True, True, 0)
        self.recipient_panel = RecipientPanel(self)
        prompt.pack_start(self.recipient_panel.default_controls, False, False, 0)
        self.recipient_panel.default_controls.set_valign(Gtk.Align.START)
        self.recipient_panel.set_border_width(8)
        self.recipient_frame = Gtk.Frame()
        self.recipient_frame.get_style_context().add_class("target-watch-frame")
        self.recipient_frame.get_style_context().add_class("target-watch-frame")
        self.recipient_frame.set_shadow_type(Gtk.ShadowType.NONE)
        self.recipient_frame.connect_after("draw", self._draw_target_watch_frame)
        self.recipient_frame.get_accessible().set_name("Target actions and overrides")
        self.recipient_frame.add(self.recipient_panel)
        self.main_split = self.window_layout.pane("targets", self.list_area, self.message_area, position=.50)
        # Permit the window to contract while retaining a usable divider range.
        self.main_split.child_set_property(self.list_area, "shrink", True)
        self.main_split.child_set_property(self.message_area, "shrink", False)
        self.main_split.connect("notify::position", self._clamp_main_split)
        self.left_workspace = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.left_workspace.pack_start(self.main_split, True, True, 0)
        self.right_workspace = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.right_workspace.pack_start(self.recipient_frame, True, True, 0)
        self.workspace_split = self.window_layout.pane("chat_recipients", self.left_workspace, self.right_workspace, horizontal=True, position=.50)
        self.overview_split = self.window_layout.pane("provider_overview", dashboard_row, self.workspace_split,
                                                     position=250)
        self.overview_split.child_set_property(dashboard_row, "resize", False)
        self.overview_split.child_set_property(dashboard_row, "shrink", False)
        self.overview_split.child_set_property(self.workspace_split, "shrink", False)
        self.recipient_panel.split.child_set_property(self.recipient_panel.list_scroller, "shrink", False)
        self.overview_split.set_has_tooltip(True)
        self.overview_split.connect("query-tooltip", self._overview_divider_tooltip)
        self.overview_split.get_accessible().set_name("Provider overview height divider")
        box.pack_start(self.overview_split, True, True, 0)
        self.default_editor.connect("resized", self._resize_default_message)
        self._install_shortcuts()
        self.logo_link.match_width(self.settings_button, GdkPixbuf.Pixbuf.new_from_file(str(asset_path("logo-lockup.png"))))
        WrappingButton._label(self.send_button).set_max_width_chars(24)
        self.default_editor.set_valign(Gtk.Align.FILL)
        self.connect("delete-event", lambda *_: self.busy)
        self.connect("destroy", self._destroy)
        self.connect("size-allocate", self._schedule_filter_layout)
        self._timers = [GLib.timeout_add_seconds(2, self.poll_runtime),
                        GLib.timeout_add_seconds(1, self.render_quota),
                        GLib.timeout_add_seconds(15, self.refresh_statuses)]
        self._configure_quota_poll(self.config.poll_seconds)
        self.refresh()
        self.refresh_installation_details()
        self.poll_runtime()
        self.refresh_quota()
        self.request_storage_refresh(force=True)

    def _install_shortcuts(self):
        group=Gtk.AccelGroup()
        self.add_accel_group(group)
        self.accelerators=group
        self.new_chat_button.add_accelerator("clicked", group, Gdk.KEY_n,
            Gdk.ModifierType.CONTROL_MASK, Gtk.AccelFlags.VISIBLE)
        self.new_ping_button.add_accelerator("clicked", group, Gdk.KEY_p,
            Gdk.ModifierType.CONTROL_MASK, Gtk.AccelFlags.VISIBLE)
        self.providers_button.add_accelerator("clicked", group, Gdk.KEY_r,
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK, Gtk.AccelFlags.VISIBLE)
        self.pause_all_button.add_accelerator("clicked", group, Gdk.KEY_p,
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK, Gtk.AccelFlags.VISIBLE)
        self.timeline_button.add_accelerator("clicked", group, Gdk.KEY_t,
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK, Gtk.AccelFlags.VISIBLE)
        self.history_button.add_accelerator("clicked", group, Gdk.KEY_h,
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK, Gtk.AccelFlags.VISIBLE)
        self.compatibility_button.add_accelerator("clicked", group, Gdk.KEY_d,
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK, Gtk.AccelFlags.VISIBLE)
        for button,key,modifiers,tip in (
            (self.refresh_button,Gdk.KEY_r,Gdk.ModifierType.CONTROL_MASK,"Check chats and statuses (Ctrl+R)"),
            (self.quota_button,Gdk.KEY_r,Gdk.ModifierType.CONTROL_MASK|Gdk.ModifierType.SHIFT_MASK,"Check quota now and wake the active monitor; the grace period still applies (Ctrl+Shift+R)"),
            (self.send_button,Gdk.KEY_Return,Gdk.ModifierType.CONTROL_MASK,"Send now acts immediately, even with monitoring off, and may resume paused goals. Goal is attempted first, then the selected message even if Goal fails or is unconfirmed. Each action has its own allowance (Ctrl+Enter)"),
            (self.settings_button,Gdk.KEY_comma,Gdk.ModifierType.CONTROL_MASK,"Open program settings (Ctrl+,)")):
            button.add_accelerator("clicked",group,key,modifiers,Gtk.AccelFlags.VISIBLE)
            button.set_tooltip_text(tip)
        for button,icon in ((self.refresh_button,"view-refresh-symbolic"),(self.quota_button,"view-refresh-symbolic"),
                            (self.settings_button,"emblem-system-symbolic"),(self.send_button,"mail-send-symbolic"),
                            (self.copy_button,"edit-copy-symbolic"),(self.open_button,"go-jump-symbolic")):
            button.set_image(Gtk.Image.new_from_icon_name(icon,Gtk.IconSize.BUTTON))
            button.set_always_show_image(True)
        for button in (self.refresh_button, self.new_ping_button, self.copy_button, self.open_button, self.send_button):
            self._wrap_button_label(button)
        self.watch_button.set_tooltip_text("Start or stop automatic quota recovery for selected targets (Space / Enter)")
        self.search.set_tooltip_text("Search chats by title, status, project or ID (Ctrl+F)")
        self.connect("key-press-event",self._keyboard)

    @staticmethod
    def _wrap_button_label(button):
        wrap_button_label(button)

    def _schedule_filter_layout(self, *_):
        if not self._filter_layout_pending:
            self._filter_layout_pending = True
            GLib.idle_add(self._update_filter_layout)

    def _update_filter_layout(self):
        self._filter_layout_pending = False
        if self.closed:
            return False
        compact = self.get_allocated_height() <= 800
        if compact == self._compact_filter_layout:
            return False
        focus = self.get_focus()
        self._compact_filter_layout = compact
        if compact:
            self.search_row.remove(self.search)
            self.search.set_size_request(100, -1)
            self.filter_toolbar.pack_start(self.search, True, True, 0)
            self.filter_toolbar.reorder_child(self.search, 1)
            self.filter_box.remove(self.provider_filter)
            self.provider_filter.set_min_children_per_line(len(self.provider_filter.buttons))
            self.provider_scroll = Gtk.ScrolledWindow()
            self.provider_scroll.set_overlay_scrolling(False)
            self.provider_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            self.provider_scroll.set_size_request(110, -1)
            self.provider_scroll.add(self.provider_filter)
            self.filter_box.pack_start(self.provider_scroll, False, False, 0)
            self.provider_scroll.show_all()
            self.list_area.set_spacing(4)
            self._schedule_active_provider_scroll()
        else:
            self.filter_toolbar.remove(self.search)
            self.search.set_size_request(-1, -1)
            self.search_row.pack_start(self.search, True, True, 0)
            viewport = self.provider_scroll.get_child()
            viewport.remove(self.provider_filter)
            self.filter_box.remove(self.provider_scroll)
            self.provider_scroll.destroy()
            self.provider_scroll = None
            self.provider_filter.set_min_children_per_line(4)
            self.filter_box.pack_start(self.provider_filter, False, False, 0)
            self.list_area.set_spacing(6)
        self.search.show()
        self.provider_filter.show()
        if focus is not None and (focus is self.search or focus.is_ancestor(self.provider_filter)):
            focus.grab_focus()
        return False

    def _schedule_active_provider_scroll(self, *_):
        def show_active():
            if self.closed or self.provider_scroll is None:
                return False
            button = self.provider_filter.buttons[self.provider_filter.get_active_id()]
            point = button.translate_coordinates(self.provider_filter, 0, 0)
            if point is not None:
                self.provider_scroll.get_hadjustment().clamp_page(point[0], point[0] + button.get_allocated_width())
            return False
        GLib.idle_add(show_active)

    def _clamp_main_split(self, pane, *_):
        extent = pane.get_allocated_height()
        if extent <= 1:
            return
        width = max(1, pane.get_allocated_width())
        list_min = self.list_area.get_preferred_height_for_width(width)[0]
        message_min = self.message_area.get_preferred_height_for_width(width)[0]
        handle = max(0, extent - self.list_area.get_allocated_height() - self.message_area.get_allocated_height())
        upper = max(0, extent - message_min - handle)
        lower = min(list_min, upper)
        position = max(lower, min(pane.get_position(), upper))
        if pane.get_position() != position:
            pane.set_position(position)

    def _resize_default_message(self, editor):
        # Consume spare log space first; enlarge the lower panel when necessary.
        width = max(100, self.message_area.get_allocated_width())
        summary_height = self.send_row.get_preferred_height_for_width(width)[0]
        required = editor.editor_size()[1] + summary_height + self.log_area.get_preferred_height()[0] + 24
        if self.message_area.get_allocated_height() < required:
            extent = self.main_split.get_allocated_height()
            minimum_list = self.list_area.get_preferred_height()[0]
            self.main_split.set_position(max(minimum_list, extent - required - 5))

    def _keyboard(self,_window,event):
        if event.keyval == Gdk.KEY_f and event.state & Gdk.ModifierType.CONTROL_MASK:
            self.search.grab_focus()
            return True
        return False

    def _tooltip(self, table, x, y, keyboard, tooltip):
        context = table.get_tooltip_context(x, y, keyboard)
        if not context or not context[0]:
            return False
        _valid, _x, _y, model, path, iterator = context
        row = model[iterator]
        if keyboard:
            column = table.get_cursor()[1]
        else:
            bx, by = table.convert_widget_to_bin_window_coords(x, y)
            hit = table.get_path_at_pos(bx, by)
            column = hit[1] if hit else None
        name = column.get_title() if column else ""
        if name == "Last active":
            tooltip.set_text(f"Last active: {row[14]}\nLast chat update recorded by Codex, shown in local time.")
            table.set_tooltip_cell(tooltip, path, column, None)
            return True
        if name == "Resume goal" and not self._goal_row_available(row[2], row[16]):
            tooltip.set_text(
                "Resume goal is not available for this row.\n"
                "Native Goal recovery requires a Codex or Antigravity chat ID; desktop windows and Claude/Muse sessions support Send message only."
            )
            table.set_tooltip_cell(tooltip, path, column, None)
            return True
        if name in ("Message status", "Goal status"):
            index = 11 if name == "Goal status" else 10
            if hasattr(tooltip,"set_markup"):
                tooltip.set_markup(status_markup(row[index],goal=index == 11,widget=self.table))
            else:
                tooltip.set_text(status_tooltip(row[index],goal=index == 11))
            table.set_tooltip_cell(tooltip, path, column, None)
            return True
        tooltip.set_text(format_target_tooltip(row, followup_count=self._followup_counts.get(row[17], 0)))
        table.set_tooltip_row(tooltip, path)
        return True

    @staticmethod
    def _status_cell(_column, renderer, model, iterator, index):
        colors = status_colors(_column.get_tree_view())
        # Reset all reusable renderer state, including after a colored row.
        renderer.set_property("foreground-set", False)
        markup, foreground = status_cell_presentation(model[iterator][index], is_goal=(index == 11), colors=colors)
        if foreground is not None:
            renderer.set_property("foreground", foreground)
        renderer.set_property("markup", markup)

    def _passive_cell(self, renderer, row):
        passive = row[18] and not (row[0] or row[12])
        renderer.set_property("cell-background-set", passive)
        if passive:
            context = self.table.get_style_context()
            found, color = context.lookup_color("theme_bg_color")
            if found:
                renderer.set_property("cell-background-rgba", color)
        if isinstance(renderer, Gtk.CellRendererText):
            renderer.set_property("style", Pango.Style.NORMAL)
        return passive

    def _refresh_followup_cache(self):
        from .followup_queue import list_followups
        try:
            items = list_followups()
        except Exception:
            items = []
        counts, issues = summarize_followups(items)
        changed = (counts != self._followup_counts) or (issues != self._followup_issues)
        self._followup_counts = counts
        self._followup_issues = issues
        return changed

    def flush_storage_worker(self, timeout: float = 2.0) -> bool:
        """Wait for queued background storage snapshot jobs to finish."""
        return self.storage_worker.flush(timeout=timeout)

    def _apply_activity_rows(self, events):
        from .activity import display_event
        for event in events:
            self.activity_cursor = max(self.activity_cursor, event["id"])
            if event["created"] <= self.log_cleared_at:
                continue
            text, level = display_event(event)
            self.status.write(text, level, timestamp=event["created"], attributed=True)

    def request_storage_refresh(self, *, force: bool = False) -> int:
        """Schedule a coalesced, RevisionTracker-gated storage snapshot off the GTK thread."""
        if self.closed:
            return self._target_snapshot_generation
        self._target_snapshot_generation += 1
        gen = self._target_snapshot_generation
        target_keys = tuple(self.targets.keys())
        once_pairs = tuple(
            (t.key, t.custom_prompt_once)
            for t in self.selected.values()
            if t.custom_prompt is not None and t.custom_prompt_once
        )
        activity_after = self.activity_cursor

        def job():
            latest = self._storage_revisions.current()
            if not force and not self._storage_revisions.has_changed("queue", "allowance", "activity", snapshot=latest):
                return None
            return load_target_storage_snapshot(
                target_keys,
                generation=gen,
                once_pairs=once_pairs,
                activity_after=activity_after,
            )

        def done(snapshot):
            if self.closed or snapshot is None:
                return
            if snapshot.generation < self._applied_storage_generation:
                return
            self._applied_storage_generation = snapshot.generation
            changed_domains = self._storage_revisions.changed_domains(snapshot.revisions)
            self._storage_revisions.mark_seen(snapshot.revisions)
            counts = {k: int(v.get("count", 0)) for k, v in snapshot.followup_counts.items() if v.get("count", 0) > 0}
            issues = {k: str(v.get("issue", "")) for k, v in snapshot.followup_counts.items() if v.get("issue")}
            followups_changed = (counts != self._followup_counts) or (issues != self._followup_issues)
            self._followup_counts = counts
            self._followup_issues = issues
            self._once_states = dict(snapshot.one_use_states)
            if snapshot.activity_rows:
                self._apply_activity_rows(snapshot.activity_rows)
                self._activity_revisions.mark_seen(snapshot.revisions)
            if followups_changed and hasattr(self, "table"):
                self.table.queue_draw()
            if followups_changed or "queue" in changed_domains or "allowance" in changed_domains:
                if hasattr(self, "recipient_panel"):
                    self.recipient_panel.request_storage_refresh(force=force)
                self._summary(only_changed=True, _refresh_storage=False)

        def failed(exc):
            if self.closed:
                return
            error = str(exc)
            if error != self.activity_error:
                self._message("Cannot read storage status: " + error, "warning")
            self.activity_error = error

        self.storage_worker.submit("target_storage", job, done, failed)
        return gen

    def _followups_changed(self):
        self.request_storage_refresh(force=True)
        if hasattr(self, "recipient_panel"):
            self.recipient_panel.request_storage_refresh(force=True)
        if hasattr(self, "table"):
            self.table.queue_draw()
        self._summary(only_changed=True)
        self._reload_saved_settings()

    def _chat_cell(self, column, renderer, model, iterator, index):
        row = model[iterator]
        passive = self._passive_cell(renderer, row)
        if index in (10, 11):
            self._status_cell(column, renderer, model, iterator, index)
            return
        renderer.set_property("foreground-set", False)
        text = row[index]
        if index == 1:
            key = row[17]
            markup = target_title_markup(
                text,
                row[2],
                self._followup_counts.get(key, 0),
                self._followup_issues.get(key, ""),
                status_colors(self.table),
            )
            if markup is not None:
                renderer.set_property("markup", markup)
                return
        if index == 16:
            text = provider_display_name(text)
        renderer.set_property("text", text)

    def _draw_target_borders(self, table, cr):
        panel = getattr(self, "recipient_panel", None)
        visible = table.get_visible_range()
        if panel is None or not visible:
            return False
        start, end = (path.get_indices()[0] for path in visible)
        x, header = table.convert_bin_window_to_widget_coords(0, 0)
        for index in range(start, end + 1):
            row = self.filtered[index]
            chosen = panel.rows.get(row[17])
            if not row[18] or chosen is None:
                continue
            bounds = table.get_background_area(row.path, None)
            y = bounds.y + header
            top = max(header, y + 2)
            bottom = y + bounds.height - 2
            if bottom > top:
                # The stripe belongs to the row, so it scrolls with its padded cells.
                cr.save()
                cr.translate(x, 0)
                draw_target_border(cr, table, top, bottom-top, getattr(chosen, "health_level", "error"))
                cr.restore()
        return False

    def _draw_target_watch_frame(self, frame, cr):
        if (self.runtime or {}).get("desktop_watch"):
            return False
        color = Gdk.RGBA()
        color.parse(status_colors(frame)["error"])
        cr.set_source_rgba(color.red, color.green, color.blue, 1)
        cr.set_line_width(2)
        cr.rectangle(1, 1, frame.get_allocated_width()-2, frame.get_allocated_height()-2)
        cr.stroke()
        return False

    def _action_cell(self, column, renderer, model, iterator, index):
        self._passive_cell(renderer, model[iterator])
        if index == 12:
            self._goal_cell(column, renderer, model, iterator, None)

    def _message(self, text, level="normal", *, provider=None):
        self.status.write(text, level, provider=provider)

    def toggle_technical_columns(self, *_):
        visible = self.technical_toggle.get_active()
        path, cursor_column = self.table.get_cursor()
        if not visible and path is not None and cursor_column in self.technical_columns:
            self.table.set_cursor(path, self.title_column)
        for column in self.technical_columns:
            column.set_visible(visible)
        if not visible:
            self.table.get_hadjustment().set_value(0)
        try:
            self.config = AppConfig.update(show_technical_columns=visible)
        except Exception as exc:
            self._message(f"Could not save table view: {exc}", "error")

    def _draw_recipient_divider(self, table, cr):
        selected_seen = False
        for row in self.filtered:
            if row[18]:
                selected_seen = True
            elif selected_seen:
                bounds = table.get_background_area(row.path, self.title_column)
                _x, y = table.convert_bin_window_to_widget_coords(0, bounds.y)
                header_height = table.convert_bin_window_to_widget_coords(0, 0)[1]
                if y > header_height:
                    color = table.get_style_context().get_color(Gtk.StateFlags.NORMAL)
                    cr.set_source_rgba(color.red, color.green, color.blue, .8)
                    cr.set_line_width(3)
                    cr.move_to(0, y)
                    cr.line_to(table.get_allocated_width(), y)
                    cr.stroke()
                break
        return False

    def _visible(self, model, iterator, _data):
        return target_matches_filter(self.provider_filter.get_active_id(), self.search.get_text(), model[iterator])

    def _provider_filter_changed(self, *_):
        self.filtered.refilter()
        self._provider_column_visibility()
        try:
            AppConfig.update(chat_provider_filter=self.provider_filter.get_active_id())
        except Exception as exc:
            self._message("Could not save chat filter: " + str(exc), "warning")

    def _provider_column_visibility(self):
        self.table_layout.columns["provider"][0].set_visible(self.provider_filter.get_active_id() == "all")

    def _first_column_padding(self, *_):
        first = next((column for column in self.table.get_columns() if column.get_visible()), None)
        for column in self.table.get_columns():
            for cell in column.get_cells():
                padding = 10 if column is first else 2
                if cell.get_property("xpad") != padding:
                    cell.set_padding(padding, 1)
                    if isinstance(cell, Gtk.CellRendererText):
                        self.table_layout._wrap(column, None, cell)

    @staticmethod
    def _goal_row_available(kind, provider):
        return goal_row_available(kind, provider)

    @staticmethod
    def _goal_cell(_column, renderer, model, iterator, _data):
        kind, provider = model[iterator][2], model[iterator][16]
        available = TargetPicker._goal_row_available(kind, provider)
        renderer.set_property("visible", available)
        renderer.set_property("activatable", available)
        renderer.set_property("sensitive", available)

    def _goal_unavailable_cell(self, _column, renderer, model, iterator, _data):
        row = model[iterator]
        self._passive_cell(renderer, row)
        available = self._goal_row_available(row[2], row[16])
        renderer.set_property("visible", not available)
        renderer.set_property("foreground-set", False)
        if not available:
            renderer.set_property("markup", "<span alpha='65%'>⊘</span>")

    def _toggle(self, _renderer, path, action="send_prompt"):
        if self.busy:
            return
        row = self.filtered[path]
        target = self.targets[row[17]]
        if action == "send_goal" and not target_goal_toggle_allowed(target):
            self._message("Resume goal needs a Codex or Antigravity chat ID. Window targets support Send message only.", "warning")
            return
        prompt, goal = row[0], row[12]
        self.update_recipient(replace(target,
            send_prompt=not prompt if action == "send_prompt" else prompt,
            send_goal=not goal if action == "send_goal" else goal))

    def _add_recipient(self, _table, path, _column):
        if not self.busy:
            self.recipient_panel.show_chat_tab()
            row = self.filtered[path]
            target = self.targets[row[17]]
            if target.key in self.selected:
                self.remove_recipient(target.key)
            else:
                self.update_recipient(replace(target, send_prompt=row[0], send_goal=row[12]))
                self.recipient_panel.select_recipient(target.key)

    def remove_recipient(self, key):
        if self.busy or key not in self.selected or not self.recipient_panel.chat_tab_active():
            return
        from .followup_store import clear_target_queue, list_followups, STOP_TRACKING_STATUSES
        target = self.selected[key]
        try:
            submitted = [item for item in list_followups(key) if item.status in STOP_TRACKING_STATUSES]
            if submitted and not self.recipient_panel.confirm_target_queue_removal(target, submitted):
                return
            removed = clear_target_queue(key, allow_stop_tracking=bool(submitted))
        except Exception as exc:
            self._message(str(exc), "error", provider=target.provider)
            return
        target = self.selected.pop(key)
        new_chat = {**target.new_chat, "message": ""} if target.new_chat is not None else None
        target = replace(target, send_prompt=False, send_goal=False, custom_prompt=None,
                         custom_prompt_once="", new_chat=new_chat)
        self.update_recipient(target, include=False)
        if removed:
            self._followups_changed()
        if submitted:
            self._message("Removed target and local queued follow-ups. Provider-held or unconfirmed work was not cancelled.",
                          "warning", provider=target.provider)

    def update_recipient(self, target, *, include=True):
        self._cancel_manual_goal_continuations()
        self.preferences[target.key] = target
        self.targets[target.key] = target
        if include:
            self.selected[target.key] = target
        # Locate by identity. A checkbox change can reorder the source model.
        for row in self.store:
            if row[17] == target.key:
                self.store.set(row.iter, [0, 12, 18], [target.send_prompt, target.send_goal, target.key in self.selected])
                break
        self._preferences_changed()
        self._main_selection_changed()

    def _preferences_changed(self, *_):
        settings_signature = self._manual_goal_settings()
        if settings_signature != self._manual_goal_settings_signature:
            self._cancel_manual_goal_continuations()
            self._manual_goal_settings_signature = settings_signature
        return self.save()

    def _default_message_changed(self, *_):
        self._save_message_edit()
        if hasattr(self, "recipient_panel"):
            self.recipient_panel.refresh_message_previews()

    def _save_message_edit(self):
        signature = self._manual_goal_settings()
        if signature != self._manual_goal_settings_signature:
            self._cancel_manual_goal_continuations()
            self._manual_goal_settings_signature = signature
        self.save(fast_message=True)

    def _finish_message_edit(self):
        self._message_edit_timer = 0
        self._summary()
        if self._message_reload_pending:
            self._message_reload_pending = False
            self._reload_saved_settings()
        return False

    def _flush_message_edit(self):
        if self._message_edit_timer:
            GLib.source_remove(self._message_edit_timer)
            self._finish_message_edit()

    def _manual_goal_settings(self):
        if not hasattr(self, "signal_buffer"):
            return None
        return self._signature(self.selected.values(), self._prompt_text())

    def _prompt_text(self):
        return self.signal_buffer.get_text(*self.signal_buffer.get_bounds(), True)

    @staticmethod
    def _signature(targets, text):
        return target_signature(targets, text)

    def dirty(self):
        return self._signature(self.selected.values(), self._prompt_text()) != self.saved_signature

    def _summary(self, saved=None, *, only_changed=False, _refresh_storage=True):
        consumed_settings = None
        latest_by_key = None
        pref_items = list(self.preferences.items())
        normalized_items = clear_consumed_custom_prompts(target for _, target in pref_items)
        for (key, target), normalized in zip(pref_items, normalized_items):
            if normalized != target:
                if consumed_settings is None:
                    consumed_settings = saved if saved is not None else AppConfig.load()
                    latest_by_key = {t.key: t for t in consumed_settings.all_targets()}
                latest = latest_by_key.get(key)
                if latest is not None:
                    normalized = replace(normalized, custom_prompt=latest.custom_prompt, custom_prompt_once=latest.custom_prompt_once)
                self.preferences[key] = normalized
                if key in self.selected:
                    self.selected[key] = normalized
                identity = target.key
                if identity in self.targets:
                    self.targets[identity] = self.targets[identity].with_preferences(normalized)
        if consumed_settings is not None:
            # Consuming an accepted one-use Message is not a user policy change.
            self._manual_goal_settings_signature = self._manual_goal_settings()
            self.saved_signature = self._signature(consumed_settings.chosen_targets(), consumed_settings.continue_prompt)
        if only_changed:
            if _refresh_storage:
                self.request_storage_refresh(force=False)
        elif self._refresh_followup_cache() and hasattr(self, "table"):
            self.table.queue_draw()
        summary_text, send_label = format_selection_summary(self.selected.values(), self._followup_counts)
        self.summary.set_text(summary_text)
        try:
            uncertain = unresolved_deliveries(self.selected.values())
        except Exception as exc:
            uncertain = []
            self._message(f"Cannot read delivery confirmation status: {exc}", "warning")
        self.review_delivery_button.set_visible(bool(uncertain))
        if uncertain:
            first = uncertain[0]
            self.review_delivery_button.set_tooltip_text(
                f"{first.provider_label} {first.action_label} for {first.title} needs confirmation. "
                "Review delivery does not resend or reset quota counts."
            )
        if self.send_button.get_label() != send_label:
            self.send_button.set_label(send_label)
            self._wrap_button_label(self.send_button)
            WrappingButton._label(self.send_button).set_max_width_chars(24)
        self.summary.set_line_wrap(True)
        message = ("Could not save automatically — retrying: " + self.autosave_error if self.autosave_error else
                   "Changes differ from saved settings. Edits save automatically." if self.dirty() else "")
        if message and message != self._save_notice:
            self._message(message, "error" if self.autosave_error else "warning")
        self._save_notice = message
        if hasattr(self, "recipient_panel") and not self._message_edit_timer:
            self.recipient_panel.render(saved, only_changed=only_changed, _refresh_storage=(only_changed and _refresh_storage))
        self._render_runtime(saved)

    def _quit_app(self, *_):
        if self.quit_app is not None:
            self.quit_app()
        else:
            self.destroy()

    def _destroy(self, *_):
        self._flush_message_edit()
        self._cancel_manual_goal_continuations()
        self.window_layout.close()
        self.table_layout.close()
        self.closed = True
        self.storage_worker.shutdown(wait=False)
        for timer in self._timers:
            GLib.source_remove(timer)
        if self.quota_timer is not None:
            GLib.source_remove(self.quota_timer)
            self.quota_timer = None
        if self.quit_on_close:
            Gtk.main_quit()

    def _background(self, job, done):
        def worker():
            try:
                value, error = job(), None
            except Exception as exc:
                value, error = None, str(exc)
            def finish():
                if not self.closed:
                    done(value, error)
                return False
            GLib.idle_add(finish)
        threading.Thread(target=worker, daemon=True).start()

    def poll_runtime(self):
        if self.closed:
            return False
        self.request_storage_refresh(force=False)
        if self.runtime_busy:
            return True
        if self.autosave_error and not self.busy:
            self.save()
        self.runtime_busy = True
        def show(value, error):
            self.runtime_busy = False
            self.runtime = value
            try:
                saved = AppConfig.load()
                if saved.provider != self.config.provider and not self.busy:
                    self._apply_provider_config(saved)
                self._configure_quota_poll(saved.poll_seconds)
                self._adopt_watch_quota()
                # Inventory may arrive before the first tray response. Start
                # checks then, and let the quota timer schedule retries.
                if any(provider not in self.quota_errors for provider in self.active_providers):
                    self.refresh_quota()
                if value is not None and (not value.get("desktop_watch") and not value.get("restarting") or
                        value.get("watch_settings") == tray_control.watch_settings(saved)):
                    self.apply_error = ""
                    self._apply_notice = ""
                self.saved_signature = self._signature(saved.chosen_targets(), saved.continue_prompt) if config_path().exists() else None
                self._summary(saved, only_changed=True)
                if hasattr(self, "recipient_panel"):
                    finished = self.recipient_panel.refresh_pings(only_changed=True)
                    if finished:
                        self.refresh_quota()
            except Exception as exc:
                self._message(f"Could not read settings: {exc}", "error")
                self._render_runtime()
        self._background(lambda: tray_control.request(timeout=1), show)
        return True

    def poll_activity(self):
        if self.closed or self.activity_busy:
            return
        from .activity import ActivityLog
        self.activity_busy = True
        cursor = self.activity_cursor

        def job():
            latest = self._activity_revisions.current()
            if not self._activity_revisions.has_changed("activity", snapshot=latest):
                return (latest, None)
            return (latest, ActivityLog().read(cursor))

        def show(payload):
            self.activity_busy = False
            latest, events = payload
            self._activity_revisions.mark_seen(latest)
            if events is None:
                return
            self.activity_error = ""
            self._apply_activity_rows(events)

        def failed(exc):
            self.activity_busy = False
            error = str(exc)
            if error != self.activity_error:
                self._message("Cannot read delivery history: " + error, "warning")
            self.activity_error = error

        self.storage_worker.submit("activity", job, show, failed)

    def _render_runtime(self, saved=None):
        if not hasattr(self, "watch_button"):
            return
        runtime = self.runtime or {}
        alive = runtime.get("desktop_watch", False)
        stopping = runtime.get("stopping", False)
        restarting = runtime.get("restarting", False)
        requested = runtime.get("watch_requested", alive)
        pending_settings = False
        try:
            pending_settings = alive and tray_control.watch_restart_settings(runtime.get("watch_settings")) != tray_control.watch_restart_settings(tray_control.watch_settings(
                saved if saved is not None else AppConfig.load()))
        except Exception:
            pass
        state, details, label_level, watch_style = format_runtime_status(self.runtime, pending_settings=pending_settings)
        effective_cfg = saved if saved is not None else self.config
        if effective_cfg.global_paused:
            details += " · Global pause active"
        self._overview_label(self.watch_label, state, label_level)
        self.watch_label.set_tooltip_text(details)
        self.monitoring_card.set_tooltip_text(details)
        self._sync_pause_controls(effective_cfg)
        self._render_overview()
        context = self.monitoring_card.get_style_context()
        if not context.has_class(watch_style):
            for name in ("watch-off", "watch-on", "watch-stopping"):
                context.remove_class(name)
            context.add_class(watch_style)
        watch_label = "Stop Desktop watch" if alive or requested else "Start Desktop watch"
        if self.watch_button.get_image() is None or self.watch_button.get_label() != watch_label:
            self.watch_button.set_label(watch_label)
            self.watch_button.set_image(Gtk.Image.new_from_icon_name(
                "media-playback-stop-symbolic" if alive or requested else "media-playback-start-symbolic", Gtk.IconSize.BUTTON))
            self.watch_button.set_always_show_image(True)
        self.watch_button.set_sensitive(not self.busy and not self.runtime_busy and (not stopping or restarting) and not runtime.get("cli_running", False))
        self.watch_button.set_tooltip_text("Monitor each selected target using its own provider's quota; the list filter does not change targets")
        self.send_button.set_sensitive(not self.busy and any(any(t.signal_actions()) for t in self.selected.values()))
        self._update_recipient_transfer()
        if hasattr(self, "recipient_panel"):
            if self.recipient_panel.refresh_health():
                self.table.queue_draw()
            if self._watch_border_on != alive:
                self._watch_border_on = alive
                self.recipient_frame.queue_draw()
        notice = runtime.get("watch_error") or runtime.get("watch_pause_reason") or ""
        if notice and notice != self._runtime_notice and hasattr(self, "status"):
            self._message(notice, "error" if runtime.get("watch_error") else "warning" if runtime.get("watch_pause_reason") else "normal")
        self._runtime_notice = notice

    def _recolor_monitoring(self, *_):
        colors = status_colors(self.monitoring_card)
        palette = tuple(colors.values())
        if palette == self.monitoring_palette:
            return
        self.monitoring_palette = palette
        self.monitoring_css.load_from_data(build_monitoring_css(colors))

    @staticmethod
    def _overview_divider_tooltip(pane, _x, y, keyboard, tooltip):
        first, second = pane.get_child1(), pane.get_child2()
        start = first.get_allocated_height()
        end = pane.get_allocated_height() - second.get_allocated_height()
        if not keyboard and not start <= y < end:
            return False
        tooltip.set_text("Resize the provider overview vertically by dragging the divider (F8, then Up / Down; Enter to keep, Esc to cancel)")
        return True

    @staticmethod
    def _overview_label(label, text, level, *, bold=False):
        set_overview_label(label, text, level, bold=bold)

    def _render_overview(self):
        value, detail = watch_check_summary(self.runtime, time.time())
        scheduled, countdown, actions = send_schedule_summary(self.runtime, time.time(), self.config.grace_seconds)
        values = ((self.next_check_label, value, True), (self.next_check_detail, detail, False),
                  (self.send_time_label, scheduled, True), (self.send_countdown_label, countdown, False))
        for label, text, bold in values:
            level = overview_status_level(text)
            self._overview_label(label, text, level, bold=bold)
        self.send_actions_label.set_text(actions)
        self.send_actions_label.set_tooltip_text(actions)
        self._render_provider_views()

    def _render_provider_views(self):
        if not hasattr(self, "monitor_tabs"):
            return
        panel = getattr(self, "recipient_panel", None)
        usage = getattr(panel, "last_usage", {})
        usage_error = getattr(panel, "ledger_error", "")
        statuses = {provider: provider_status(provider, targets=list(self.selected.values()),
            config=getattr(panel, "view_config", self.config), usage=usage, quota=self.quotas.get(provider),
            error=self.quota_errors.get(provider, ""), notices=self.provider_notices.get(provider, ""),
            checked_at=self.quota_checked.get(provider), runtime=self.runtime,
            installed=provider in self.installed_providers, now=time.time(), usage_error=usage_error)
            for provider in PROVIDERS}
        for provider, status in statuses.items():
            status['installation'] = self.provider_details.get(provider, '')
        self.monitor_tabs.update(statuses, self.quota_interval)
        # Before the first inventory, installations are unknown, not missing.
        # Narrowing the filter then would replace the saved chat filter with All.
        known = self.installed_providers if self.inventory_seen else PROVIDERS
        self.provider_filter.set_visible_providers(known)
        paused_set = frozenset(self.config.paused_providers)
        for provider, status in statuses.items():
            detail = status["selection"] + "\n" + (status["error"] or status["notices"] or
                ("Monitoring on" if status["monitored"] else "Monitoring off"))
            if provider in self.provider_details:
                detail = self.provider_details[provider] + "\n" + detail
            self.provider_filter.set_status(
                provider,
                status["state"],
                detail,
                installed=provider in known,
                paused=(self.config.global_paused or provider in paused_set),
            )
        states = [status["state"] for status in statuses.values()]
        level = next((level for level in ("error", "warning", "enabled") if level in states), "off")
        self.provider_filter.set_status("all", level, "All providers · " +
            "; ".join(provider.title() + ": " + status["state"] for provider, status in statuses.items()))

    def clear_log(self, *_):
        self.log_cleared_at = time.time()
        self.status.clear()

    def save_log(self, *_):
        chooser = Gtk.FileChooserDialog(title="Save program log", transient_for=self, modal=True,
            action=Gtk.FileChooserAction.SAVE)
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Save log", Gtk.ResponseType.ACCEPT)
        chooser.set_default_response(Gtk.ResponseType.ACCEPT)
        chooser.set_do_overwrite_confirmation(True)
        chooser.set_current_name(self.status.default_filename())
        file_filter = Gtk.FileFilter()
        file_filter.set_name("Text files")
        file_filter.add_pattern("*.txt")
        chooser.add_filter(file_filter)
        try:
            if chooser.run() == Gtk.ResponseType.ACCEPT:
                filename = chooser.get_filename()
                if not filename:
                    raise OSError("Choose a file name.")
                self.status.save_to(filename)
        except OSError as exc:
            self._message("Could not save program log: " + str(exc), "error")
        finally:
            chooser.destroy()

    def _sync_pause_controls(self, config=None):
        if not hasattr(self, "pause_all_button"):
            return
        cfg = config if config is not None else self.config
        global_paused = bool(getattr(cfg, "global_paused", False))
        paused_set = frozenset(getattr(cfg, "paused_providers", ()) or ())
        self._updating_pause_controls = True
        try:
            ctx = self.pause_all_button.get_style_context()
            if global_paused:
                self.pause_all_button.set_label("Resume all")
                self.pause_all_button.set_image(Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON))
                self.pause_all_button.set_tooltip_text(
                    "Resume automatic deliveries across all providers; individually paused providers stay paused (Ctrl+Shift+P)"
                )
                self.pause_all_button.get_accessible().set_name("Resume all automatic deliveries")
                ctx.add_class("pause-all-active")
            else:
                self.pause_all_button.set_label("Pause all")
                self.pause_all_button.set_image(Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.BUTTON))
                self.pause_all_button.set_tooltip_text(
                    "Pause all automatic deliveries across every provider without stopping monitoring or losing watch state (Ctrl+Shift+P)"
                )
                self.pause_all_button.get_accessible().set_name("Pause all automatic deliveries")
                ctx.remove_class("pause-all-active")

            menu_ctx = self.provider_pause_menu_button.get_style_context()
            if paused_set:
                self.provider_pause_menu_label.set_text(f"Paused ({len(paused_set)})")
                self.provider_pause_menu_button.set_tooltip_text(
                    "Pause or resume automatic deliveries per provider (" + ", ".join(sorted(paused_set)) + " paused)"
                )
                menu_ctx.add_class("provider-pause-active")
            else:
                self.provider_pause_menu_label.set_text("Pause providers...")
                self.provider_pause_menu_button.set_tooltip_text(
                    "Pause automatic deliveries for individual providers without affecting others"
                )
                menu_ctx.remove_class("provider-pause-active")

            for provider, btn in self.provider_pause_buttons.items():
                is_paused = provider in paused_set
                btn.set_active(is_paused)
                label = PROVIDER_LABELS.get(provider, provider)
                btn_ctx = btn.get_style_context()
                if is_paused:
                    btn.set_label(f"{label} (paused)")
                    btn.set_image(Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON))
                    btn.set_tooltip_text(f"Resume automatic deliveries for {label} (Space / Enter)")
                    btn_ctx.add_class("provider-pause-active")
                else:
                    btn.set_label(label)
                    btn.set_image(Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.BUTTON))
                    btn.set_tooltip_text(f"Pause automatic deliveries for {label} without affecting other providers (Space / Enter)")
                    btn_ctx.remove_class("provider-pause-active")
        finally:
            self._updating_pause_controls = False

    def toggle_pause_all(self, *_):
        new_paused = not bool(self.config.global_paused)
        try:
            self.config = AppConfig.set_global_paused(new_paused)
        except Exception as exc:
            self._message(f"Could not save pause state: {exc}", "error")
            return
        self._sync_pause_controls(self.config)
        self._render_provider_views()
        self._message(
            "Paused all automatic deliveries; watch state is preserved."
            if new_paused
            else "Resumed automatic deliveries globally.",
            "warning" if new_paused else "success",
        )
        command = "pause_all" if new_paused else "resume_all"
        self._background(lambda: tray_control.request(command, timeout=1), lambda value, _err: setattr(self, "runtime", value) if value is not None else None)

    def _provider_pause_toggled(self, button, provider):
        if self._updating_pause_controls:
            return
        self.toggle_provider_pause(provider, paused=button.get_active())

    def toggle_provider_pause(self, provider, *, paused=None):
        target_state = (provider not in self.config.paused_providers) if paused is None else bool(paused)
        try:
            self.config = AppConfig.set_provider_paused(provider, target_state)
        except Exception as exc:
            self._sync_pause_controls(self.config)
            self._message(f"Could not update pause state for {provider}: {exc}", "error")
            return
        self._sync_pause_controls(self.config)
        self._render_provider_views()
        label = PROVIDER_LABELS.get(provider, provider)
        self._message(
            f"Paused automatic deliveries for {label}; other providers continue normally."
            if target_state
            else f"Resumed automatic deliveries for {label}.",
            "warning" if target_state else "success",
            provider=provider,
        )
        command = "pause_provider" if target_state else "resume_provider"
        self._background(lambda: tray_control.request(command, provider=provider, timeout=1), lambda value, _err: setattr(self, "runtime", value) if value is not None else None)

    def toggle_watch(self, *_, ensure_started=False, wait_for_block=False):
        from .followup_queue import pending_target_keys
        followup_keys = pending_target_keys()
        active_recipients = [t for t in self.selected.values() if any(t.signal_actions()) or t.key in followup_keys]
        if ensure_started and self.runtime and (self.runtime.get("desktop_watch") or self.runtime.get("watch_requested") or self.runtime.get("restarting")):
            return
        if self.runtime and (self.runtime.get("desktop_watch") or self.runtime.get("watch_requested")):
            command = "stop-watch"
        else:
            if self.dirty() and not self.save():
                return
            if not active_recipients:
                self._message("Enable Send message, Resume goal, or queue a follow-up for at least one target before starting Desktop watch.", "warning")
                return
            if not self._messages_ready():
                return
            command = "start-watch-blocked" if wait_for_block else "start-watch"
        def control():
            try:
                live = tray_control.request(timeout=1)
            except OSError:
                if command not in ("start-watch", "start-watch-blocked", "start-cli"):
                    raise
                from .desktop_launch import desktop_command
                args = desktop_command() if getattr(sys, "frozen", False) else [sys.executable, "-m", "recharge_ai_task.tray"]
                subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                deadline = time.monotonic() + 10
                while True:
                    try:
                        live = tray_control.request(timeout=1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Tray did not start; check the tray log")
                        time.sleep(.2)
            starting = command in ("start-watch", "start-watch-blocked")
            if wait_for_block and not live.get("quota_blocked_start"):
                raise RuntimeError("Restart the tray to safely start monitoring when adding a quota-blocked target.")
            if starting and live.get("per_target_signals") is not True:
                raise RuntimeError("Restart the tray to use per-target Prompt / Goal signals; the running tray is an older version.")
            if starting and any(t.provider != "codex" for t in active_recipients) and not live.get("unified_providers"):
                raise RuntimeError("Restart the tray to monitor targets from multiple providers.")
            uses_policies = self.config.prompt_limit is not None or self.config.goal_limit is not None or any(
                t.custom_prompt is not None or t.prompt_limit is not None or t.goal_limit is not None for t in active_recipients)
            if starting and uses_policies and not live.get("recipient_policies"):
                raise RuntimeError("Restart the tray to enforce target messages and continuation limits.")
            if starting and any(t.custom_prompt_once for t in active_recipients) and not live.get("one_use_messages"):
                raise RuntimeError("Restart the tray to use Send only once custom messages.")
            if starting and any(t.key in followup_keys for t in active_recipients) and not live.get("followup_queue"):
                raise RuntimeError("Restart the tray to run queued follow-up monitoring.")
            if ensure_started and (live.get("desktop_watch") or live.get("watch_requested") or live.get("restarting")):
                return live
            return tray_control.request(command)
        def show(value):
            self.runtime = value
            self._render_runtime()
            self._message(f"{PROVIDER_LABELS.get(self.config.provider, self.config.provider)} launched in a terminal." if command == "start-cli" else
                          "Desktop watch is stopping." if value.get("stopping") else "Desktop watch started." if value.get("desktop_watch") else "Desktop watch is off.")
        self._work(control, show)

    def _configure_quota_poll(self, seconds):
        interval = max(1, int(seconds))
        if self.quota_timer is not None and self.quota_interval == interval:
            return
        if self.quota_timer is not None:
            GLib.source_remove(self.quota_timer)
        self.quota_interval = interval
        self.quota_timer = GLib.timeout_add(interval * 1000, self._periodic_quota_refresh)

    def _periodic_quota_refresh(self):
        if self.closed:
            return False
        self.refresh_quota()
        return True

    def _watch_observations(self):
        if not self.runtime or not self.runtime.get("desktop_watch") or not self.runtime.get("shared_quota"):
            return {}
        progress = self.runtime.get("watch_progress") or {}
        if isinstance(progress.get("providers"), dict):
            return progress["providers"]
        provider = (self.runtime.get("watch_settings") or {}).get("provider", "codex")
        return {provider: progress}

    def _adopt_watch_quota(self):
        for provider, progress in self._watch_observations().items():
            error = str(progress.get("quota_error") or "")
            snapshot = progress.get("quota_snapshot")
            if snapshot is not None:
                try:
                    self.quotas[provider] = quota_from_snapshot(snapshot)
                    self.quota_updated = progress.get("checked_at") or time.time()
                    self.quota_checked[provider] = progress.get("checked_at")
                except (TypeError, ValueError, KeyError) as exc:
                    error = "Invalid monitoring quota snapshot: " + str(exc)
            self.quota_errors[provider] = error
        self._sync_quota_display()

    def _sync_quota_display(self):
        self.quota = self.quotas.get("codex") or next(iter(self.quotas.values()), None)
        self.quota_error = "; ".join(f"{PROVIDER_LABELS.get(p, p)}: {e}" for p, e in self.quota_errors.items() if e)
        self._render_quota_summary()

    def refresh_quota(self, *_):
        if self.closed:
            return False
        if self.quota_busy or self.runtime is None and self.runtime_busy:
            return True
        self._adopt_watch_quota()
        if _ and self.runtime and self.runtime.get("desktop_watch") and self.runtime.get("manual_quota_check"):
            def checked(value, error):
                if error:
                    self._message("Could not wake quota monitoring: " + error, "warning")
                self.poll_runtime()
            self._background(lambda: tray_control.request("check-quota"), checked)
        providers = tuple(p for p in self.active_providers if p not in self._watch_observations())
        if not providers:
            return True
        self.quota_busy = True
        self.quota_button.set_sensitive(False)
        self.quota_button.set_label("Checking quota…")
        def show(value, error):
            self.quota_busy = False
            self.quota_button.set_sensitive(True)
            self.quota_button.set_label("Check quota now")
            if error:
                self._message("Quota refresh failed: " + error, "error")
                self.quota_errors.update(dict.fromkeys(providers, error))
            for provider, (quota, problem) in (value or {}).items():
                self.quota_errors[provider] = problem or ""
                if quota is not None:
                    self.quotas[provider] = quota
                    self.quota_updated = time.time()
                    self.quota_checked[provider] = self.quota_updated
            self._sync_quota_display()
            self._render_overview()
        def read_quota():
            from concurrent.futures import ThreadPoolExecutor
            config = AppConfig.load()
            def one(provider):
                try:
                    if provider in TERMINAL_PROVIDERS or provider in ("opencode", "gemini"):
                        # No shared quota exists; never borrow another provider's.
                        return provider, (None, None)
                    elif provider == "antigravity":
                        value = fetch_antigravity_quota(config.antigravity_path)
                    elif provider == "muse":
                        value = fetch_muse_quota(config.muse_path)
                    elif provider == "claude":
                        value = fetch_claude_quota()
                    else:
                        value = fetch_quota(discover_codex(config.codex_path))
                    return provider, (value, None)
                except Exception as exc:
                    return provider, (None, str(exc))
            with ThreadPoolExecutor(max_workers=len(providers)) as pool:
                return dict(pool.map(one, providers))
        self._background(read_quota, show)
        return True

    def render_quota(self):
        if self.closed:
            return False
        self._render_overview()
        self._render_quota_summary()
        if hasattr(self, "recipient_panel") and hasattr(self.recipient_panel, "ping_group"):
            self.recipient_panel.ping_group.update_countdowns()
        return True

    def _render_quota_summary(self):
        self.quota_label.update(
            inventory_seen=self.inventory_seen,
            installed_providers=self.installed_providers,
            quotas=self.quotas,
            quota_errors=self.quota_errors,
            quota_interval=self.quota_interval,
            quota_error=self.quota_error,
        )

    def _apply_provider_config(self, config):
        self._cancel_manual_goal_continuations()
        self.config = config
        self.set_title("Recharge AI-task")

    def _cancel_manual_goal_continuations(self):
        workers, self._manual_goal_continuations = self._manual_goal_continuations, []
        for worker in workers:
            worker.cancel()

    def _manual_goal_targets(self):
        if self.closed:
            return ()
        return tuple(self.selected.values())

    def _manual_goal_status(self, message):
        if self.closed:
            return
        def show():
            if not self.closed:
                self._message(message, "warning", provider="codex")
            return False
        GLib.idle_add(show)

    def settings(self, *_):
        from .settings_ui import SettingsDialog
        config = SettingsDialog(self).edit()
        if config is not None:
            self._apply_provider_config(config)
            self._configure_quota_poll(config.poll_seconds)
            self._reload_saved_settings()
            self.refresh()
            self.refresh_installation_details()
            self.refresh_quota()
            self._render_runtime()

    def _busy(self, active):
        self.busy = active
        for button in self.buttons:
            button.set_sensitive(not active)
        self.signal.set_sensitive(not active)
        self.table.set_sensitive(not active)
        self.settings_button.set_sensitive(not active)
        self.recipient_panel.set_sensitive(not active)
        self.recipient_panel.default_controls.set_sensitive(not active)
        self._render_runtime()

    def _work(self, job, done, *, provider=None):
        self._busy(True)
        def worker():
            try:
                result, error = job(), None
            except Exception as exc:
                result, error = None, str(exc)
            def finish():
                self._busy(False)
                if error:
                    self._message(error, "error", provider=provider)
                else:
                    done(result)
                return False
            GLib.idle_add(finish)
        threading.Thread(target=worker, daemon=True).start()

    def _apply_inventory(self, inventory):
        previous_installations = self.installed_providers
        seen = self.inventory_seen
        self.inventory_seen = True
        if inventory.provider_details:
            self.provider_details = inventory.provider_details
        providers = tuple(dict.fromkeys((*inventory.providers, *(t.provider for t in inventory.targets), *(t.provider for t in self.selected.values()))))
        self.installed_providers = (inventory.installed_providers if inventory.installed_providers is not None else
            inventory.providers or tuple({target.provider for target in inventory.targets}))
        if seen and previous_installations != self.installed_providers and not inventory.provider_details and not self.installation_busy:
            self.refresh_installation_details()
        if providers != self.active_providers:
            self.active_providers = providers
            self.refresh_quota()
        live = {t.key: t.with_preferences(self.preferences.get(t.key)) for t in inventory.targets}
        # A created task keeps its accounting identity even after removal from
        # the recipient panel and later re-selection from the main chat list.
        for key, saved in list(self.preferences.items()):
            if saved.new_chat is None:
                continue
            from .queued_chats import hydrate
            saved = hydrate(saved)
            native_key = replace(saved, tracking_key="").key
            discovered = live.pop(native_key, None)
            if discovered:
                saved = replace(discovered.with_preferences(saved), tracking_key=key, new_chat=saved.new_chat)
            if discovered or saved.kind == "new_chat" or key in self.selected:
                live[key] = saved
            self.preferences[key] = saved
        for key, saved in list(self.selected.items()):
            if saved.new_chat is not None:
                saved = live.get(key, self.preferences[key])
                self.selected[key] = saved
                self.preferences[key] = saved
            else:
                self.selected[key] = live.get(key, replace(saved, task_status="Unavailable", goal_status="Unavailable")).with_preferences(saved)
        targets = {**live, **{k: t for k, t in self.selected.items() if k not in live}}
        self.targets = dict(targets)
        # Update existing rows in place so refresh preserves focus and scrolling.
        rows = {}
        for index in range(len(self.store) - 1, -1, -1):
            row = self.store[index]
            key = row[17]
            if key not in targets:
                self.store.remove(row.iter)
            else:
                rows[key] = row.iter
        for key, target in targets.items():
            choice = self.selected.get(key)
            values = format_target_row_values(
                target,
                choice=choice,
                is_live=(key in live),
                is_selected=(key in self.selected),
            )
            iterator = rows.get(key)
            if iterator is None:
                self.store.append(values)
            elif list(self.store[iterator]) != values:
                self.store.set(iterator, list(range(len(values))), values)
        self.provider_notices = {p: "\n".join(rows) for p, rows in inventory.provider_warnings.items()}
        scoped_warnings = {warning for rows in inventory.provider_warnings.values() for warning in rows}
        warnings = "\n".join(w for w in inventory.warnings if w not in scoped_warnings)
        if warnings and warnings != self._inventory_notice:
            self._message(warnings, "warning")
        self._inventory_notice = warnings
        self.inventory_status.set_text(
            format_inventory_status(len(inventory.targets), len(inventory.warnings), timestamp=time.strftime("%H:%M:%S"))
        )
        self._summary()

    def refresh_installation_details(self):
        """Populate visible executable/version metadata independently at startup."""
        self.installation_generation += 1
        generation = self.installation_generation
        self.installation_busy = True
        def show(details, error):
            if self.closed or generation != self.installation_generation:
                return
            self.installation_busy = False
            if error:
                self.provider_details = {provider: 'Installation information unavailable: '+error for provider in PROVIDERS}
            else:
                self.provider_details.update(details or {})
            self._render_provider_views()
        self._background(installation_details, show)

    def refresh_providers(self, *_):
        if self.closed or self.provider_check_busy or self.busy:
            return
        self.provider_check_busy = True
        self.installation_generation += 1
        self.installation_busy = False
        self.providers_button.set_sensitive(False)
        self.providers_button.set_label("Checking providers…")
        # Serialize with a chat refresh so an older inventory cannot overwrite
        # newly detected installations when the two workers finish out of order.
        def start():
            if self.closed:
                return False
            if self.discovery_busy:
                return True
            self.discovery_busy = True
            def show(inventory, error):
                self.discovery_busy = False
                self.provider_check_busy = False
                self.providers_button.set_sensitive(True)
                self.providers_button.set_label("Check providers")
                if error:
                    self._message("Provider check failed: " + error, "error")
                else:
                    self._apply_inventory(inventory)
                    self._message("Provider installations, versions and chats checked.")
                    # The explicit action also wakes existing provider workers.
                    # Existing grace periods and independent schedules still apply.
                    def quotas():
                        if self.closed:
                            return False
                        if self.quota_busy or self.runtime is None and self.runtime_busy:
                            return True
                        self.refresh_quota(self.providers_button)
                        return False
                    if quotas():
                        GLib.timeout_add(100, quotas)
            self._background(check_providers, show)
            return False
        if start():
            GLib.timeout_add(100, start)

    def refresh(self, *_, automatic=False):
        if self.closed or self.discovery_busy or self.busy:
            return
        self.discovery_busy = True
        if not automatic:
            self.inventory_status.set_text("Refreshing targets and statuses…")
        def show(inventory, error):
            self.discovery_busy = False
            if error:
                # Retain the recipients, but never display stale state as current.
                for row in self.store:
                    row[10], row[11] = "Unavailable", "Unavailable"
                self.filtered.refilter()
                self.inventory_status.set_text("Status refresh failed; see messages below")
                self._message(f"Status refresh failed: {error}", "error")
            else:
                self._apply_inventory(inventory)
        self._background(discover_targets, show)

    def refresh_statuses(self):
        if self.closed:
            return False
        self.refresh(automatic=True)
        return True

    def _queue_selection_sync(self, *_):
        # Finish GTK's cursor/selection update before changing editor widgets.
        # One idle callback also coalesces the signals emitted by one key press.
        if self._selection_pending:
            return
        self._selection_pending = True
        def sync():
            self._selection_pending = False
            if not self.closed:
                self._main_selection_changed()
            return False
        GLib.idle_add(sync)

    def _main_selection_changed(self, *_):
        selection_signature = self._manual_goal_settings()
        if selection_signature != self._manual_goal_settings_signature:
            self._cancel_manual_goal_continuations()
            self._manual_goal_settings_signature = selection_signature
        self._update_recipient_transfer()
        if not hasattr(self, "recipient_panel") or self.recipient_panel.updating:
            return
        try:
            target = self._row_target()
        except ValueError:
            return
        self.recipient_panel.select_recipient(target.key, preserve_selection=True, open_chat=False)

    def _update_recipient_transfer(self):
        if not hasattr(self, "recipient_panel"):
            return
        button = self.recipient_panel.transfer
        try:
            target = self._row_target()
        except ValueError:
            button.set_sensitive(False)
            button.set_tooltip_text("Choose a chat in the main list to add or remove it (Enter / Space)")
            button.get_accessible().set_name("Add or remove selected chat")
            return
        member = target.key in self.selected
        icon = "go-previous-symbolic" if member else "go-next-symbolic"
        if button.get_image().get_icon_name()[0] != icon:
            button.set_image(TransferArrow(icon))
        action = "Remove from" if member else "Add to"
        button.get_accessible().set_name(action + " Targets & actions")
        detail = ("Both actions will be turned off; custom text, limits and counts are retained." if member else
                  "Goal and Message will stay off. Nothing is sent.")
        button.set_tooltip_text(f"{action} Targets & actions: {target.title}. {detail} (Enter / Space)")
        button.set_sensitive(not self.busy)

    def transfer_recipient(self, *_):
        if self.busy or not self.recipient_panel.chat_tab_active():
            return
        try:
            target = self._row_target()
        except ValueError:
            return
        if target.key in self.selected:
            self.remove_recipient(target.key)
        else:
            self.update_recipient(replace(target, send_prompt=False, send_goal=False))
            self.recipient_panel.select_recipient(target.key)

    def highlight_recipient(self, key):
        """Reveal the same stable target identity without changing its actions."""
        target = self.selected.get(key)
        if target is None:
            return

        def matching_path():
            for row in self.filtered:
                if row[17] == target.key:
                    return row.path
            return None

        path = matching_path()
        if path is None and self.provider_filter.get_active_id() not in ("all", target.provider):
            self.provider_filter.set_active_id(target.provider)
            path = matching_path()
        if path is None and self.search.get_text():
            self.search.set_text("")
            self.filtered.refilter()
            path = matching_path()
        if path is not None:
            self.table.get_selection().select_path(path)
            self.table.scroll_to_cell(path, self.title_column, True, .5, 0)

    def _row_target(self):
        model, iterator = self.table.get_selection().get_selected()
        if iterator is None:
            raise ValueError("Choose a row first")
        row = model[iterator]
        return self.targets[row[17]]

    def open_row(self, *_):
        try:
            self.recipient_panel.show_chat_tab()
            target = self._row_target()
            self._work(lambda: open_target(target), lambda _: self._message("Chat opened. Refresh to update the list.", provider=target.provider), provider=target.provider)
        except Exception as exc:
            self._message(str(exc), "error")

    def new_chat(self, *_):
        from .new_chat_ui import NewChatDialog
        self.recipient_panel.show_chat_tab()
        existing = getattr(self, "new_chat_dialog", None)
        if existing is not None and not existing.closed:
            existing.present()
            return
        provider = self.provider_filter.get_active_id()
        if provider == "all":
            provider = self.config.provider
        cwd, profile = "", ""
        try:
            target = self._row_target()
            cwd = target.cwd
            if target.provider == "codex" and target.kind == "thread":
                profile = target.instance
        except ValueError:
            pass
        def created(result, error):
            if self.closed:
                return
            self._message(str(error) if error else result.detail, "error" if error else "normal",
                          provider=self.new_chat_dialog.provider.get_active_id())
            if result and result.target is not None:
                self.update_recipient(result.target)
                self.recipient_panel.select_recipient(result.target.key)
            self.refresh()
        self.new_chat_dialog = NewChatDialog(self, targets=list(self.targets.values()), provider=provider,
                                            cwd=cwd, profile=profile, on_created=created)

    def new_ping(self, *_, ping=None):
        from .ping_ui import PingDialog
        self.recipient_panel.show_quota_pings_tab()
        existing = getattr(self, "ping_dialog", None)
        if existing is not None and not existing.closed:
            if ping is None and not existing.editing:
                existing.present()
                return
            existing.destroy()
        provider = self.provider_filter.get_active_id()
        if provider == "all" and hasattr(self, "recipient_panel"):
            rp_filter = self.recipient_panel.provider_filter.get_active_id()
            if rp_filter != "all":
                provider = rp_filter
        if provider == "all":
            provider = self.installed_providers[0] if self.installed_providers else "codex"

        def saved(ping_cfg, is_new):
            if self.closed:
                return
            dialog = getattr(self, "ping_dialog", None)
            created = getattr(dialog, "saved_pings", (ping_cfg,)) if (is_new and dialog is not None) else (ping_cfg,)
            if len(created) > 1:
                names = ", ".join(item.display_name() for item in created)
                self._message(f"Created {len(created)} quota pings: {names}", "normal", provider=ping_cfg.provider)
            else:
                verb = "Created" if is_new else "Updated"
                self._message(f"{verb} quota ping: {ping_cfg.display_name()}", "normal", provider=ping_cfg.provider)
            if hasattr(self, "recipient_panel"):
                self.recipient_panel.refresh_pings()

        self.ping_dialog = PingDialog(
            self,
            ping=ping,
            provider=provider,
            targets=list(self.targets.values()),
            quotas=self.quotas,
            on_saved=saved,
        )

    def _quota_resets_map(self) -> dict[str, float]:
        from .quota import quota_windows

        now = time.time()
        resets: dict[str, float] = {}
        for provider, quota in self.quotas.items():
            future = [float(w.resets_at) for w in quota_windows(quota) if getattr(w, "resets_at", None) and w.resets_at > now]
            if future:
                resets[provider] = min(future)
        return resets

    def open_timeline(self, *_):
        from .timeline_ui import show_upcoming_timeline_dialog

        return show_upcoming_timeline_dialog(
            self,
            config_loader=lambda: self.config,
            quota_resets_provider=self._quota_resets_map,
            storage_worker=self.storage_worker,
        )

    def open_history(self, *_):
        from .history_ui import show_global_history_dialog

        return show_global_history_dialog(self, storage_worker=self.storage_worker)

    def open_compatibility(self, *_):
        from .compatibility_ui import show_provider_compatibility_dialog

        return show_provider_compatibility_dialog(
            self,
            provider_details_loader=lambda: dict(self.provider_details),
            installed_loader=lambda: self.installed_providers if self.inventory_seen else None,
            paused_loader=lambda: list(self.config.paused_providers),
            storage_worker=self.storage_worker,
        )

    def copy_row(self, *_):
        try:
            target = self._row_target()
            Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(target.deeplink or target.id, -1)
            self._message("Copied.", provider=target.provider)
        except Exception as exc:
            self._message(str(exc), "error")

    def save(self, *_, fast_message=False):
        if not fast_message:
            self._flush_message_edit()
        # Save synchronously and atomically: rapid checkbox changes cannot race
        # each other, discovery, window closing, or watch startup. Empty prompt
        # drafts may be saved, but sending/watching validates them separately.
        try:
            prompt_text = self._prompt_text()
            previous_watch = None

            def _apply(config):
                nonlocal previous_watch
                previous_watch = tray_control.watch_restart_settings(tray_control.watch_settings(config))
                self.preferences.update(self.selected)
                config.desktop_targets = [t.to_dict() for t in self.preferences.values()]
                config.recipient_keys = list(self.selected)
                config.continue_prompt = prompt_text
                config.mode = "desktop"

            config = AppConfig.update(_apply)
        except Exception as exc:
            self.autosave_error = str(exc)
            self._summary()
            return False
        self.config = config
        self.autosave_error = ""
        self.saved_signature = self._signature(self.selected.values(), config.continue_prompt)
        live_edit = (self.runtime or {}).get("live_messages") and previous_watch == tray_control.watch_restart_settings(tray_control.watch_settings(config))
        if fast_message:
            self._message_reload_pending |= not live_edit
            if self._message_edit_timer:
                GLib.source_remove(self._message_edit_timer)
            self._message_edit_timer = GLib.timeout_add(350, self._finish_message_edit)
        else:
            self._summary()
            if not live_edit:
                self._reload_saved_settings()
        return True

    def _reload_saved_settings(self):
        self.apply_error = ""
        self.apply_revision += 1
        revision = self.apply_revision
        def applied(value, error):
            if revision != self.apply_revision:
                return
            self.apply_error = error or ""
            if error and error != self._apply_notice:
                self._message("Could not apply saved settings: " + error, "error")
            self._apply_notice = error or ""
            if value is not None:
                self.runtime = value
            self._summary()
            self.poll_runtime()
        self._background(lambda: tray_control.request("reload"), applied)

    def custom_message_status(self, target, *, saved_config=None):
        return evaluate_custom_message_status(
            target,
            limit_config=self.config if saved_config is None else saved_config,
            load_saved_config=AppConfig.load if saved_config is None else (lambda: saved_config),
            autosave_error=self.autosave_error,
            apply_error=self.apply_error,
            runtime=self.runtime,
            watch_settings_fn=tray_control.watch_settings,
            watch_restart_settings_fn=tray_control.watch_restart_settings,
        )

    def uncertain_delivery_status(self, target):
        """Return the explicit review status for one target's uncertain send."""
        return recovery_status(target)

    def review_uncertain_delivery(self, target):
        """Open explicit resolution for one target; never retries automatically."""
        delivery = unresolved_delivery(target)
        if delivery is None:
            self._message(f"No uncertain delivery needs review for {target.title}.", "info")
            return False
        from .delivery_recovery_ui import show_delivery_recovery_dialog
        resolved = show_delivery_recovery_dialog(self, delivery)
        if resolved is None:
            return False
        self._message(
            f"{target.title}: delivery marked {resolved.state}; quota count reset remains separate.",
            "warning" if resolved.state != "accepted" else "success",
            provider=target.provider,
        )
        self.request_storage_refresh(force=True)
        self.refresh_statuses()
        return True

    def _review_selected_delivery(self, *_):
        try:
            deliveries = unresolved_deliveries(self.selected.values())
        except Exception as exc:
            self.review_delivery_button.set_visible(False)
            self._message(f"Cannot read delivery confirmation status: {exc}", "warning")
            return False
        if not deliveries:
            self.review_delivery_button.set_visible(False)
            self._message("No uncertain delivery needs review for the selected targets.", "info")
            return False
        delivery = deliveries[0]
        target = delivery.target
        if target is None or target.key not in self.selected:
            self._message("The selected target changed. Refresh delivery status before reviewing.", "warning")
            self._summary()
            return False
        return self.review_uncertain_delivery(target)

    def _messages_ready(self, targets=None):
        try:
            invalid = invalid_messages(self.selected.values() if targets is None else targets, self._prompt_text(), AppConfig.load())
        except Exception as exc:
            self._message(f"Cannot validate delivery settings: {exc}", "error")
            return False
        if invalid:
            from .delivery_status import status_summary
            self._message("Enter a message for targets with Send message enabled: " +
                          ", ".join(f"{t.title} [{status_summary(t)}]" for t in invalid), "warning")
            return False
        return True

    def send(self, *_):
        self._send_targets()

    def send_recipient(self, key):
        self._send_targets(key)

    def _send_targets(self, key=None):
        self._flush_message_edit()
        if self.busy or not self.recipient_panel.chat_tab_active():
            return
        targets = list(self.selected.values()) if key is None else [self.selected[key]] if key in self.selected else []
        selected = [t for t in targets if any(t.signal_actions())]
        if not selected:
            self._message("Enable at least one target action before sending.", "warning")
            return
        text = self._prompt_text()
        if not self._messages_ready(selected):
            return
        progress = f"Sending now to {selected[0].title}…" if key is not None else f"Sending now to {len(selected)} selected targets…"
        self._message(progress, "success")
        def deliver_and_push():
            from .followup_queue import push_ready_native_followups
            from .manual_goal_continuation import capture_goals
            fingerprints = capture_goals(selected)
            results = send_signals(selected, text, manual=True, expected_goals=fingerprints)
            native_notes = []
            for result in results:
                if (result.success and not result.skipped and result.target.provider == "codex"
                        and "goal" not in result.completed_actions and result.target.goal_status != "Active"):
                    for outcome in push_ready_native_followups(result.target, source="manual", require_active=False):
                        native_notes.append((result.target, outcome))
            return results, native_notes, fingerprints

        def show(payload):
            if self.closed:
                return
            results, native_notes, fingerprints = payload
            accepted = sum(r.success and not r.skipped for r in results)
            skipped = sum(r.skipped for r in results)
            failed = sum(not r.success for r in results)
            from .delivery_status import append_status
            for result in results:
                self._message(f"{result.target.title} [{result.target.id}]: {append_status(result.detail, result.target)}",
                              "error" if not result.success else "warning" if result.skipped else "success", provider=result.target.provider)
            for target_item, outcome in native_notes:
                level = followup_outcome_level(outcome.status)
                self._message(f"{target_item.title} [{target_item.id}]: {outcome.detail}", level, provider=target_item.provider)
            self._message(f"Signals: {accepted} accepted, {skipped} skipped, {failed} failed.",
                          "error" if failed else "warning" if skipped else "success")
            self.request_storage_refresh(force=True)
            self.poll_activity()
            self.refresh_statuses()
            from .manual_goal_continuation import ManualGoalContinuations
            worker = ManualGoalContinuations(
                selected,
                fingerprints,
                results,
                lambda: tuple(self.selected.values()),
                status=self._manual_goal_status,
            ).start()
            self._manual_goal_continuations.append(worker)
        self._work(deliver_and_push, show)


def main(*, settings=False):
    window = TargetPicker()
    window.show_all()
    if settings:
        GLib.idle_add(lambda: window.settings() or False)
    Gtk.main()
    return 0
