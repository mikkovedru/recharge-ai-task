"""Pure helpers and GTK views for the global execution history dashboard."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import time
from typing import Any

from .config import PROVIDER_LABELS, PROVIDER_SHORT_NAMES
from .followup_ui_helpers import escape_markup, truncate_preview

_STATUS_TONES: Mapping[str, tuple[str, str]] = {
    "accepted": ("Accepted", "success"),
    "verified": ("Verified", "success"),
    "sent": ("Sent", "success"),
    "attempting": ("Attempting", "info"),
    "skipped": ("Skipped", "warning"),
    "uncertain": ("Uncertain", "error"),
    "failed": ("Failed", "error"),
    "error": ("Error", "error"),
}

_GTK_CLASSES: dict[str, type] = {}


@dataclass(frozen=True)
class HistoryFilter:
    """Filter criteria for the global execution history view."""

    provider: str = "all"
    project: str = "all"
    action: str = "all"
    status: str = "all"
    session_query: str = ""


@dataclass(frozen=True)
class HistoryRow:
    """Immutable view model for one row in the global execution history table."""

    event_id: int
    time_text: str
    created: float
    provider: str
    provider_label: str
    project_name: str
    session_title: str
    action: str
    action_label: str
    status: str
    status_label: str
    status_tone: str
    detail: str
    message_preview: str
    tooltip_text: str


def history_status_display(status: str) -> tuple[str, str]:
    """Return ``(label, tone)`` for an execution history status value."""
    key = str(status or "").strip().lower()
    if key in _STATUS_TONES:
        return _STATUS_TONES[key]
    label = key.replace("_", " ").capitalize() if key else "Unknown"
    return label, "muted"


def history_action_display(action: str) -> str:
    """Return a concise readable label for an execution history action."""
    raw = str(action or "").strip()
    if not raw:
        return "—"
    return raw.replace("_", " ").capitalize()


def distinct_filter_options(entries: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Collect sorted unique filter values across activity rows."""
    providers = sorted({str(e.get("provider") or "").strip().lower() for e in entries if str(e.get("provider") or "").strip()})
    projects = sorted({str(e.get("project_name") or "").strip() for e in entries if str(e.get("project_name") or "").strip()})
    actions = sorted({str(e.get("action") or "").strip().lower() for e in entries if str(e.get("action") or "").strip()})
    statuses = sorted({str(e.get("status") or "").strip().lower() for e in entries if str(e.get("status") or "").strip()})
    return {
        "providers": providers,
        "projects": projects,
        "actions": actions,
        "statuses": statuses,
    }


def filter_history_entries(
    entries: Sequence[Mapping[str, Any]],
    filt: HistoryFilter | None = None,
) -> list[HistoryRow]:
    """Filter and project raw activity dicts into newest-first :class:`HistoryRow` items."""
    criteria = filt if filt is not None else HistoryFilter()
    want_provider = (criteria.provider or "all").strip().lower()
    want_project = (criteria.project or "all").strip()
    want_action = (criteria.action or "all").strip().lower()
    want_status = (criteria.status or "all").strip().lower()
    session_needle = (criteria.session_query or "").strip().casefold()

    rows: list[HistoryRow] = []
    for entry in entries:
        provider = str(entry.get("provider") or "").strip().lower()
        project = str(entry.get("project_name") or "").strip()
        session_title = str(entry.get("title") or "").strip()
        action = str(entry.get("action") or "").strip().lower()
        status = str(entry.get("status") or "").strip().lower()

        if want_provider != "all" and provider != want_provider:
            continue
        if want_project.lower() != "all" and project != want_project:
            continue
        if want_action != "all" and action != want_action:
            continue
        if want_status != "all" and status != want_status:
            continue
        if session_needle and not any(
            session_needle in str(entry.get(field) or "").casefold()
            for field in ("title", "detail", "message")
        ):
            continue

        created = float(entry.get("created") or 0.0)
        time_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created)) if created > 0 else "—"
        provider_label = PROVIDER_SHORT_NAMES.get(provider, provider.title() if provider else "—")
        action_label = history_action_display(action)
        status_label, status_tone = history_status_display(status)
        detail = str(entry.get("detail") or "").strip()
        message_preview = truncate_preview(str(entry.get("message") or ""), max_len=160)
        source = str(entry.get("source") or "").strip()

        tip_lines = [
            f"{session_title or '—'} ({PROVIDER_LABELS.get(provider, provider_label)})",
            f"Time: {time_text}",
            f"Project: {project or '—'}",
            f"Action: {action_label}" + (f" ({source})" if source else ""),
            f"Status: {status_label}",
        ]
        if detail:
            tip_lines.append(f"Detail: {detail}")
        if message_preview:
            tip_lines.append(f"Message: {message_preview}")

        rows.append(
            HistoryRow(
                event_id=int(entry.get("id") or 0),
                time_text=time_text,
                created=created,
                provider=provider,
                provider_label=provider_label,
                project_name=project or "—",
                session_title=session_title or "—",
                action=action,
                action_label=action_label,
                status=status,
                status_label=status_label,
                status_tone=status_tone,
                detail=detail,
                message_preview=message_preview,
                tooltip_text="\n".join(tip_lines),
            )
        )

    rows.sort(key=lambda r: (r.created, r.event_id), reverse=True)
    return rows


def history_summary_text(filtered: Sequence[HistoryRow], total: int) -> str:
    """Build a concise summary string for the history header bar."""
    if total <= 0:
        return "No execution history recorded"
    shown = len(filtered)
    if shown == total:
        noun = "event" if total == 1 else "events"
        return f"{total} execution {noun}"
    return f"Showing {shown} of {total} execution events"


def format_history_copy(entries: Sequence[Mapping[str, Any]], *, details_only: bool = False) -> str:
    """Copy stored values, never the truncated on-screen message preview."""
    if details_only:
        return "\n\n".join(str(entry.get("detail") or "") for entry in entries)
    return json.dumps([dict(entry) for entry in entries], ensure_ascii=False, indent=2)


def _build_gtk_classes() -> dict[str, type]:
    if _GTK_CLASSES:
        return _GTK_CLASSES

    from gi.repository import Gdk, Gtk, Pango
    from .status_display import status_colors

    class GlobalHistoryView(Gtk.Box):
        """Reusable execution history table with provider/project/action/status/session filters."""

        def __init__(
            self,
            *,
            storage_worker=None,
            loader: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        ) -> None:
            super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self._storage_worker = storage_worker
            self._loader = loader
            self._entries: list[dict[str, Any]] = []
            self._syncing_combos = False
            self.rows: list[HistoryRow] = []

            top_bar = Gtk.Box(spacing=8)
            self.summary_label = Gtk.Label(label="No execution history recorded", xalign=0)
            self.summary_label.set_line_wrap(True)
            self.summary_label.set_width_chars(1)
            self.summary_label.set_max_width_chars(1)
            top_bar.pack_start(self.summary_label, True, True, 0)

            self.copy_details_button = Gtk.Button(label="Copy details")
            self.copy_all_button = Gtk.Button(label="Copy all data")
            for button, details_only, tip in (
                (self.copy_details_button, True, "Copy only detail messages for selected rows (Ctrl+Shift+C)"),
                (self.copy_all_button, False, "Copy all stored fields for selected rows as JSON (Ctrl+C)"),
            ):
                button.set_image(Gtk.Image.new_from_icon_name("edit-copy-symbolic", Gtk.IconSize.BUTTON))
                button.set_always_show_image(True)
                button.set_tooltip_text(tip)
                button.connect("clicked", lambda _button, details=details_only: self.copy_selected(details_only=details))
                top_bar.pack_start(button, False, False, 0)

            self.clear_button = Gtk.Button(label="Clear filters")
            self.clear_button.set_image(Gtk.Image.new_from_icon_name("edit-clear-symbolic", Gtk.IconSize.BUTTON))
            self.clear_button.set_always_show_image(True)
            self.clear_button.set_tooltip_text("Reset all execution history filters")
            self.clear_button.connect("clicked", self.clear_filters)
            top_bar.pack_start(self.clear_button, False, False, 0)

            self.refresh_button = Gtk.Button(label="Refresh")
            self.refresh_button.set_image(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON))
            self.refresh_button.set_always_show_image(True)
            self.refresh_button.set_tooltip_text("Refresh execution history (Ctrl+R)")
            self.refresh_button.connect("clicked", lambda *_: self.refresh(use_worker=False))
            top_bar.pack_start(self.refresh_button, False, False, 0)
            self.pack_start(top_bar, False, False, 0)

            filters = Gtk.Box(spacing=6)
            self.provider_filter = self._make_combo("All providers", "Filter history by provider")
            self.project_filter = self._make_combo("All projects", "Filter history by project")
            self.action_filter = self._make_combo("All actions", "Filter history by action")
            self.status_filter = self._make_combo("All statuses", "Filter history by outcome status")
            self.session_search = Gtk.SearchEntry(placeholder_text="Search title or details…")
            self.session_search.set_tooltip_text("Filter history by session title, detail or message substring")
            self.session_search.connect("search-changed", self._on_filter_changed)
            for caption, widget in (
                ("Provider:", self.provider_filter),
                ("Project:", self.project_filter),
                ("Action:", self.action_filter),
                ("Status:", self.status_filter),
            ):
                filters.pack_start(Gtk.Label(label=caption), False, False, 0)
                filters.pack_start(widget, False, False, 0)
            filters.pack_start(self.session_search, True, True, 0)
            self.pack_start(filters, False, False, 0)

            # Columns: time, provider, project, session, action, status, detail, tooltip, status_tone, event_id
            self.store = Gtk.ListStore(str, str, str, str, str, str, str, str, str, str)
            self.tree = Gtk.TreeView(model=self.store)
            self.tree.set_has_tooltip(True)
            self.tree.connect("query-tooltip", self._on_query_tooltip)
            self.tree.get_accessible().set_name("Global execution history")
            selection = self.tree.get_selection()
            selection.set_mode(Gtk.SelectionMode.MULTIPLE)
            selection.connect("changed", lambda *_: self._update_copy_actions())
            self.copy_menu = Gtk.Menu()
            self.copy_details_menu_item = Gtk.MenuItem(label="Copy details")
            self.copy_all_menu_item = Gtk.MenuItem(label="Copy all data")
            for item, details_only in ((self.copy_details_menu_item, True), (self.copy_all_menu_item, False)):
                item.connect("activate", lambda _item, details=details_only: self.copy_selected(details_only=details))
                self.copy_menu.append(item)
            self.copy_menu.show_all()
            self.tree.connect("button-press-event", self._copy_context_menu)
            self.tree.connect("popup-menu", self._copy_keyboard_menu)
            self.tree.connect("key-press-event", self._copy_key)
            self.connect("destroy", lambda *_: self.copy_menu.destroy())

            col_specs = (
                ("Time", 0, 145, False),
                ("Provider", 1, 90, False),
                ("Project", 2, 120, True),
                ("Session", 3, 180, True),
                ("Action", 4, 115, False),
                ("Status", 5, 95, False),
                ("Detail", 6, 230, True),
            )
            for title, idx, width, ellipsize in col_specs:
                renderer = Gtk.CellRendererText()
                if ellipsize:
                    renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
                column = Gtk.TreeViewColumn(title, renderer, text=idx)
                column.set_resizable(True)
                column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
                column.set_fixed_width(width)
                if idx == 5:
                    column.set_cell_data_func(renderer, self._render_status_cell)
                self.tree.append_column(column)

            self.scroller = Gtk.ScrolledWindow()
            self.scroller.set_shadow_type(Gtk.ShadowType.IN)
            self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            self.scroller.set_min_content_height(240)
            self.scroller.add(self.tree)
            self.pack_start(self.scroller, True, True, 0)

            self.empty_label = Gtk.Label(label="No execution history matches the current filters.", margin=12)
            self.empty_label.set_line_wrap(True)
            self.empty_label.set_no_show_all(True)
            self.pack_start(self.empty_label, False, False, 0)
            self.show_all()
            self._update_empty_state()
            self._update_copy_actions()

        def _selected_entries(self):
            model, paths = self.tree.get_selection().get_selected_rows()
            by_id = {str(entry.get("id") or 0): entry for entry in self._entries}
            return [by_id[model[path][9]] for path in paths if model[path][9] in by_id]

        def _update_copy_actions(self):
            enabled = self.tree.get_selection().count_selected_rows() > 0
            for control in (self.copy_details_button, self.copy_all_button,
                            self.copy_details_menu_item, self.copy_all_menu_item):
                control.set_sensitive(enabled)

        def copy_selected(self, *, details_only=False):
            entries = self._selected_entries()
            if not entries:
                return False
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(format_history_copy(entries, details_only=details_only), -1)
            clipboard.store()
            return True

        def _copy_context_menu(self, tree, event):
            if event.button != 3:
                return False
            hit = tree.get_path_at_pos(int(event.x), int(event.y))
            selection = tree.get_selection()
            if hit and not selection.path_is_selected(hit[0]):
                selection.unselect_all()
                selection.select_path(hit[0])
            tree.grab_focus()
            self._update_copy_actions()
            self.copy_menu.popup_at_pointer(event)
            return True

        def _copy_keyboard_menu(self, *_):
            self._update_copy_actions()
            self.copy_menu.popup_at_widget(self.tree, Gdk.Gravity.NORTH_WEST, Gdk.Gravity.NORTH_WEST, None)
            return True

        def _copy_key(self, _tree, event):
            if event.state & Gdk.ModifierType.CONTROL_MASK and event.keyval in (Gdk.KEY_c, Gdk.KEY_C):
                return self.copy_selected(details_only=bool(event.state & Gdk.ModifierType.SHIFT_MASK))
            return False

        def _make_combo(self, all_label: str, tooltip: str):
            combo = Gtk.ComboBoxText()
            combo.append("all", all_label)
            combo.set_active_id("all")
            combo.set_tooltip_text(tooltip)
            combo.connect("changed", self._on_filter_changed)
            return combo

        def _render_status_cell(self, column, renderer, model, iterator, _data):
            text = model[iterator][5]
            tone = model[iterator][8]
            colors = status_colors(column.get_tree_view())
            dark = colors["success"] != "#137333"
            accent = "#64b5f6" if dark else "#0b57d0"
            renderer.set_property("foreground-set", False)
            color = {
                "success": colors["success"],
                "warning": colors["warning"],
                "error": colors["error"],
                "info": accent,
            }.get(tone)
            escaped = escape_markup(text)
            if color:
                renderer.set_property("markup", f"<span foreground='{color}' weight='bold'>{escaped}</span>")
            else:
                renderer.set_property("text", text)

        def _on_query_tooltip(self, tree, x, y, keyboard, tooltip):
            context = tree.get_tooltip_context(x, y, keyboard)
            if not context or not context[0]:
                return False
            _ok, _x, _y, model, path, iterator = context
            tooltip.set_text(model[iterator][7])
            tree.set_tooltip_row(tooltip, path)
            return True

        def _populate_combo(self, combo, all_label: str, values: Sequence[str], label_fn=None):
            previous = combo.get_active_id() or "all"
            combo.remove_all()
            combo.append("all", all_label)
            for value in values:
                combo.append(value, label_fn(value) if label_fn else value)
            combo.set_active_id(previous if previous in values else "all")

        def current_filter(self) -> HistoryFilter:
            return HistoryFilter(
                provider=self.provider_filter.get_active_id() or "all",
                project=self.project_filter.get_active_id() or "all",
                action=self.action_filter.get_active_id() or "all",
                status=self.status_filter.get_active_id() or "all",
                session_query=self.session_search.get_text(),
            )

        def clear_filters(self, *_):
            self._syncing_combos = True
            try:
                self.provider_filter.set_active_id("all")
                self.project_filter.set_active_id("all")
                self.action_filter.set_active_id("all")
                self.status_filter.set_active_id("all")
                self.session_search.set_text("")
            finally:
                self._syncing_combos = False
            self._rebuild_rows()

        def _on_filter_changed(self, *_):
            if not self._syncing_combos:
                self._rebuild_rows()

        def _update_empty_state(self):
            has_rows = bool(self.rows)
            self.empty_label.set_visible(not has_rows)
            self.scroller.set_visible(has_rows)

        def _rebuild_rows(self):
            model, paths = self.tree.get_selection().get_selected_rows()
            selected_ids = {model[path][9] for path in paths}
            self.rows = filter_history_entries(self._entries, self.current_filter())
            self.store.clear()
            for row in self.rows:
                iterator = self.store.append([
                    row.time_text,
                    row.provider_label,
                    row.project_name,
                    row.session_title,
                    row.action_label,
                    row.status_label,
                    row.detail,
                    row.tooltip_text,
                    row.status_tone,
                    str(row.event_id),
                ])
                if str(row.event_id) in selected_ids:
                    self.tree.get_selection().select_iter(iterator)
            self.summary_label.set_text(history_summary_text(self.rows, len(self._entries)))
            self._update_empty_state()
            self._update_copy_actions()

        def apply_entries(self, entries: Sequence[Mapping[str, Any]]) -> None:
            self._entries = [dict(e) for e in entries]
            opts = distinct_filter_options(self._entries)
            self._syncing_combos = True
            try:
                self._populate_combo(
                    self.provider_filter,
                    "All providers",
                    opts["providers"],
                    lambda p: PROVIDER_SHORT_NAMES.get(p, p.title()),
                )
                self._populate_combo(self.project_filter, "All projects", opts["projects"])
                self._populate_combo(self.action_filter, "All actions", opts["actions"], history_action_display)
                self._populate_combo(
                    self.status_filter,
                    "All statuses",
                    opts["statuses"],
                    lambda s: history_status_display(s)[0],
                )
            finally:
                self._syncing_combos = False
            self._rebuild_rows()

        def refresh(self, *_, use_worker: bool | None = None) -> None:
            """Load execution history entries (via ``storage_worker`` when enabled)."""
            should_use_worker = (self._storage_worker is not None) if use_worker is None else bool(use_worker)

            def load():
                if self._loader is not None:
                    return list(self._loader())
                from .activity import ActivityLog

                return ActivityLog().query(limit=3000)

            if should_use_worker and self._storage_worker is not None:
                self._storage_worker.submit("history", load, self.apply_entries)
            else:
                self.apply_entries(load())

    class GlobalHistoryDialog(Gtk.Window):
        """Resizable non-modal window hosting :class:`GlobalHistoryView`."""

        def __init__(
            self,
            parent: Gtk.Window | None = None,
            *,
            storage_worker=None,
            loader: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        ) -> None:
            super().__init__(title="Global execution history")
            self.closed = False
            if parent is not None:
                self.set_transient_for(parent)
            self.set_default_size(1020, 480)
            self.set_size_request(700, 320)
            container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
            self.history_view = GlobalHistoryView(storage_worker=storage_worker, loader=loader)
            container.pack_start(self.history_view, True, True, 0)
            self.add(container)
            self.connect("key-press-event", self._on_key_press)
            self.connect("destroy", self._on_destroy)
            self.history_view.refresh()

        def _on_key_press(self, _widget, event) -> bool:
            if event.keyval == Gdk.KEY_Escape:
                self.destroy()
                return True
            if event.keyval == Gdk.KEY_r and (event.state & Gdk.ModifierType.CONTROL_MASK):
                self.history_view.refresh(use_worker=False)
                return True
            return False

        def _on_destroy(self, *_):
            self.closed = True

    _GTK_CLASSES["GlobalHistoryView"] = GlobalHistoryView
    _GTK_CLASSES["GlobalHistoryDialog"] = GlobalHistoryDialog
    return _GTK_CLASSES


def show_global_history_dialog(
    parent,
    *,
    storage_worker=None,
    loader: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
):
    """Open or focus the single ``GlobalHistoryDialog`` attached to ``parent``."""
    existing = getattr(parent, "history_dialog", None)
    if existing is not None and not getattr(existing, "closed", True):
        existing.history_view.refresh()
        existing.present()
        return existing
    dialog_cls = _build_gtk_classes()["GlobalHistoryDialog"]
    dialog = dialog_cls(parent, storage_worker=storage_worker, loader=loader)
    dialog.show_all()
    if parent is not None:
        parent.history_dialog = dialog
    return dialog


def __getattr__(name: str):
    if name in {"GlobalHistoryView", "GlobalHistoryDialog"}:
        return _build_gtk_classes()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "HistoryFilter",
    "HistoryRow",
    "distinct_filter_options",
    "filter_history_entries",
    "history_action_display",
    "history_status_display",
    "history_summary_text",
    "show_global_history_dialog",
]
