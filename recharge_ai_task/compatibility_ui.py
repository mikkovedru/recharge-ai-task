"""Pure helpers and GTK views for the provider compatibility matrix dashboard."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from .followup_ui_helpers import escape_markup
from .provider_registry import PROVIDER_REGISTRY

CAPABILITY_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("shared_quota", "Shared quota", "Reads account-level quota windows directly from the provider."),
    ("native_goals", "Native goals", "Supports native provider Goal or objective resume."),
    ("native_queue", "Native queue", "Supports pushing queued follow-up messages into the provider's native queue."),
    ("native_queue_cancellation", "Queue cancel", "Supports remotely cancelling already-submitted native queue items."),
    ("headless_delivery", "Headless", "Can deliver continuations headlessly via CLI, IPC, or ACP."),
    ("desktop_delivery", "Desktop", "Can deliver into an active desktop window or app session."),
    ("terminal_wrapper", "Terminal wrap", "Runs through a wrapped terminal session."),
    ("multiple_profiles", "Multi-profile", "Supports isolating multiple account or configuration profiles."),
    ("quota_ping", "Quota ping", "Supports lightweight pings to start rolling quota windows."),
    ("new_chat_model_selection", "Model select", "Supports selecting model or effort when queuing a new chat."),
)

_GTK_CLASSES: dict[str, type] = {}


@dataclass(frozen=True)
class ProviderCompatibilityRow:
    """Immutable row model describing one provider's capabilities and live status."""

    provider: str
    display_name: str
    installed: bool | None
    status_label: str
    status_tone: str
    capabilities: Mapping[str, bool]
    notes: tuple[str, ...]
    probe_detail: str
    tooltip_text: str
    permission_summary: str = ""


def capability_cell_text(supported: bool) -> str:
    """Return a compact visual glyph for a boolean provider capability."""
    return "✓" if supported else "—"


def _format_permission_summary(adapter) -> str:
    contract = adapter.permission_contract
    reject_text = (
        "Interactive permission prompts are declined automatically."
        if contract.reject_interactive_permission_prompts
        else "Interactive permission prompts are not auto-declined."
    )
    flags = ", ".join(contract.forbidden_cli_flags) if contract.forbidden_cli_flags else "none"
    return f"{reject_text} Forbidden CLI flags: {flags}."


def build_compatibility_rows(
    *,
    installed_providers: Sequence[str] | None = None,
    provider_details: Mapping[str, str] | None = None,
    paused_providers: Sequence[str] = (),
) -> list[ProviderCompatibilityRow]:
    """Build compatibility rows dynamically from ``PROVIDER_REGISTRY``."""
    installed_set = None if installed_providers is None else {p.strip().lower() for p in installed_providers}
    paused_set = {p.strip().lower() for p in paused_providers}
    details_map = provider_details or {}

    rows: list[ProviderCompatibilityRow] = []
    for adapter in PROVIDER_REGISTRY.values():
        caps_obj = adapter.capabilities
        cap_map = MappingProxyType({attr: bool(getattr(caps_obj, attr)) for attr, _label, _tip in CAPABILITY_COLUMNS})
        installed = None if installed_set is None else (adapter.name in installed_set)
        is_paused = adapter.name in paused_set
        if is_paused:
            status_label, status_tone = "Paused", "warning"
        elif installed is True:
            status_label, status_tone = "Installed", "success"
        elif installed is False:
            status_label, status_tone = "Not detected", "muted"
        else:
            status_label, status_tone = "Checking", "muted"

        notes = tuple(caps_obj.notes)
        probe_detail = str(details_map.get(adapter.name) or "").strip()
        permission_summary = _format_permission_summary(adapter)

        supported_names = [label for attr, label, _tip in CAPABILITY_COLUMNS if cap_map[attr]]
        unsupported_names = [label for attr, label, _tip in CAPABILITY_COLUMNS if not cap_map[attr]]
        tip_lines = [
            f"{adapter.display_name} ({status_label})",
            f"Probe: {probe_detail or 'No probe details recorded'}",
            f"Supported: {', '.join(supported_names) if supported_names else 'None'}",
            f"Unsupported: {', '.join(unsupported_names) if unsupported_names else 'None'}",
        ]
        if notes:
            tip_lines.append("Notes: " + " | ".join(notes))
        tip_lines.append(f"Permissions: {permission_summary}")

        rows.append(
            ProviderCompatibilityRow(
                provider=adapter.name,
                display_name=adapter.display_name,
                installed=installed,
                status_label=status_label,
                status_tone=status_tone,
                capabilities=cap_map,
                notes=notes,
                probe_detail=probe_detail,
                tooltip_text="\n".join(tip_lines),
                permission_summary=permission_summary,
            )
        )
    return rows


def compatibility_summary_text(rows: Sequence[ProviderCompatibilityRow]) -> str:
    """Summarize provider count, detected installations, and active pauses."""
    total = len(rows)
    if total == 0:
        return "No providers registered"
    known = [r for r in rows if r.installed is not None]
    paused = sum(1 for r in rows if r.status_label == "Paused")
    if not known:
        base = f"{total} providers: installation check pending"
        return f"{base}, {paused} paused" if paused else base
    installed = sum(1 for r in rows if r.installed is True)
    parts = [f"{installed} installed"]
    if paused:
        parts.append(f"{paused} paused")
    return f"{total} providers: " + ", ".join(parts)


def format_provider_detail_text(row: ProviderCompatibilityRow) -> str:
    """Format the selectable detail pane text for one selected provider row."""
    lines = [
        f"{row.display_name} [{row.provider}] — {row.status_label}",
        f"Probe details: {row.probe_detail or 'No CLI/version details available.'}",
        f"Permission contract: {row.permission_summary}",
    ]
    if row.notes:
        lines.append("Limitations & notes:")
        lines.extend(f"• {note}" for note in row.notes)
    else:
        lines.append("Limitations & notes: None recorded.")
    return "\n".join(lines)


def _build_gtk_classes() -> dict[str, type]:
    if _GTK_CLASSES:
        return _GTK_CLASSES

    from gi.repository import Gdk, Gtk, Pango
    from .status_display import status_colors

    class ProviderCompatibilityView(Gtk.Box):
        """Capability matrix table and resizable details pane backed by ``PROVIDER_REGISTRY``."""

        def __init__(
            self,
            *,
            provider_details_loader: Callable[[], Mapping[str, str]] | None = None,
            installed_loader: Callable[[], Sequence[str] | None] | None = None,
            paused_loader: Callable[[], Sequence[str]] | None = None,
            storage_worker=None,
        ) -> None:
            super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self._provider_details_loader = provider_details_loader
            self._installed_loader = installed_loader
            self._paused_loader = paused_loader
            self._storage_worker = storage_worker
            self.rows: list[ProviderCompatibilityRow] = []

            top_bar = Gtk.Box(spacing=8)
            self.summary_label = Gtk.Label(label="Loading providers…", xalign=0)
            self.summary_label.set_line_wrap(True)
            top_bar.pack_start(self.summary_label, True, True, 0)

            self.refresh_button = Gtk.Button(label="Refresh")
            self.refresh_button.set_image(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON))
            self.refresh_button.set_always_show_image(True)
            self.refresh_button.set_tooltip_text("Refresh provider probes (Ctrl+R)")
            self.refresh_button.connect("clicked", lambda *_: self.refresh(use_worker=False))
            top_bar.pack_start(self.refresh_button, False, False, 0)
            self.pack_start(top_bar, False, False, 0)

            # Columns: provider, display_name, status, status_tone, <10 capability glyphs>, notes, tooltip
            cap_count = len(CAPABILITY_COLUMNS)
            col_types = [str, str, str, str] + [str] * cap_count + [str, str]
            self.store = Gtk.ListStore(*col_types)
            self._notes_idx = 4 + cap_count
            self._tooltip_idx = self._notes_idx + 1

            self.tree = Gtk.TreeView(model=self.store)
            self.tree.set_has_tooltip(True)
            self.tree.connect("query-tooltip", self._on_query_tooltip)
            self.tree.get_selection().connect("changed", self._on_selection_changed)
            self.tree.get_accessible().set_name("Provider compatibility matrix")

            def _add_col(title: str, model_idx: int, width: int, *, tooltip: str = "", ellipsize: bool = False, data_func=None):
                renderer = Gtk.CellRendererText()
                if ellipsize:
                    renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
                column = Gtk.TreeViewColumn(title, renderer, text=model_idx)
                header = Gtk.Label(label=title)
                if tooltip:
                    header.set_tooltip_text(tooltip)
                header.show()
                column.set_widget(header)
                column.set_resizable(True)
                column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
                column.set_fixed_width(width)
                if data_func is not None:
                    column.set_cell_data_func(renderer, data_func)
                self.tree.append_column(column)

            _add_col("Provider", 1, 155, tooltip="Provider registered in PROVIDER_REGISTRY")
            _add_col("Status", 2, 100, tooltip="Live detection and pause status", data_func=self._render_status_cell)
            for offset, (_attr, label, tip) in enumerate(CAPABILITY_COLUMNS):
                model_idx = 4 + offset
                _add_col(
                    label,
                    model_idx,
                    82,
                    tooltip=tip,
                    data_func=lambda col, rend, model, it, _d, idx=model_idx: self._render_cap_cell(col, rend, model, it, idx),
                )
            _add_col("Notes", self._notes_idx, 240, tooltip="Recorded capability limitations and notes", ellipsize=True)

            table_scroller = Gtk.ScrolledWindow()
            table_scroller.set_shadow_type(Gtk.ShadowType.IN)
            table_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            table_scroller.set_min_content_height(160)
            table_scroller.add(self.tree)

            self.detail_label = Gtk.Label(label="Select a provider to inspect probe details and permission policy.", xalign=0, yalign=0)
            self.detail_label.set_line_wrap(True)
            self.detail_label.set_selectable(True)
            self.detail_label.set_margin_start(10)
            self.detail_label.set_margin_end(10)
            self.detail_label.set_margin_top(8)
            self.detail_label.set_margin_bottom(8)
            detail_scroller = Gtk.ScrolledWindow()
            detail_scroller.set_shadow_type(Gtk.ShadowType.IN)
            detail_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            detail_scroller.set_min_content_height(90)
            detail_scroller.add(self.detail_label)

            self.paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
            self.paned.pack1(table_scroller, True, False)
            self.paned.pack2(detail_scroller, False, False)
            self.paned.set_position(250)
            self.pack_start(self.paned, True, True, 0)
            self.show_all()

        def _render_status_cell(self, column, renderer, model, iterator, _data):
            text = model[iterator][2]
            tone = model[iterator][3]
            colors = status_colors(column.get_tree_view())
            renderer.set_property("foreground-set", False)
            color = {"success": colors["success"], "warning": colors["warning"], "error": colors["error"]}.get(tone)
            escaped = escape_markup(text)
            if color:
                renderer.set_property("markup", f"<span foreground='{color}' weight='bold'>{escaped}</span>")
            else:
                renderer.set_property("text", text)

        def _render_cap_cell(self, column, renderer, model, iterator, model_idx):
            glyph = model[iterator][model_idx]
            colors = status_colors(column.get_tree_view())
            renderer.set_property("xalign", 0.5)
            renderer.set_property("foreground-set", False)
            if glyph == "✓":
                renderer.set_property("markup", f"<span foreground='{colors['success']}' weight='bold'>✓</span>")
            else:
                renderer.set_property("markup", "<span alpha='60%'>—</span>")

        def _on_query_tooltip(self, tree, x, y, keyboard, tooltip):
            context = tree.get_tooltip_context(x, y, keyboard)
            if not context or not context[0]:
                return False
            _ok, _x, _y, model, path, iterator = context
            tooltip.set_text(model[iterator][self._tooltip_idx])
            tree.set_tooltip_row(tooltip, path)
            return True

        def _on_selection_changed(self, selection):
            model, iterator = selection.get_selected()
            if iterator is None:
                return
            provider = model[iterator][0]
            row = next((r for r in self.rows if r.provider == provider), None)
            if row is not None:
                self.detail_label.set_text(format_provider_detail_text(row))

        def apply_state(
            self,
            *,
            installed_providers: Sequence[str] | None = None,
            provider_details: Mapping[str, str] | None = None,
            paused_providers: Sequence[str] = (),
        ) -> None:
            selection = self.tree.get_selection()
            model, prev_it = selection.get_selected()
            prev_provider = model[prev_it][0] if prev_it is not None else None

            self.rows = build_compatibility_rows(
                installed_providers=installed_providers,
                provider_details=provider_details,
                paused_providers=paused_providers,
            )
            self.store.clear()
            restore_it = None
            for row in self.rows:
                values = [
                    row.provider,
                    row.display_name,
                    row.status_label,
                    row.status_tone,
                    *[capability_cell_text(row.capabilities[attr]) for attr, _label, _tip in CAPABILITY_COLUMNS],
                    " · ".join(row.notes) if row.notes else "—",
                    row.tooltip_text,
                ]
                it = self.store.append(values)
                if prev_provider and row.provider == prev_provider:
                    restore_it = it
            self.summary_label.set_text(compatibility_summary_text(self.rows))
            target_it = restore_it if restore_it is not None else self.store.get_iter_first()
            if target_it is not None:
                selection.select_iter(target_it)

        def refresh(self, *_, use_worker: bool | None = None) -> None:
            should_use_worker = (self._storage_worker is not None) if use_worker is None else bool(use_worker)

            def load():
                installed = self._installed_loader() if self._installed_loader is not None else None
                details = dict(self._provider_details_loader() or {}) if self._provider_details_loader is not None else {}
                paused = list(self._paused_loader() or ()) if self._paused_loader is not None else []
                return installed, details, paused

            def done(payload):
                installed, details, paused = payload
                self.apply_state(installed_providers=installed, provider_details=details, paused_providers=paused)

            if should_use_worker and self._storage_worker is not None:
                self._storage_worker.submit("compatibility", load, done)
            else:
                done(load())

    class ProviderCompatibilityDialog(Gtk.Window):
        """Resizable non-modal window hosting :class:`ProviderCompatibilityView`."""

        def __init__(
            self,
            parent: Gtk.Window | None = None,
            *,
            provider_details_loader: Callable[[], Mapping[str, str]] | None = None,
            installed_loader: Callable[[], Sequence[str] | None] | None = None,
            paused_loader: Callable[[], Sequence[str]] | None = None,
            storage_worker=None,
        ) -> None:
            super().__init__(title="Provider compatibility matrix")
            self.closed = False
            if parent is not None:
                self.set_transient_for(parent)
            self.set_default_size(1100, 460)
            self.set_size_request(720, 320)
            container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
            self.compatibility_view = ProviderCompatibilityView(
                provider_details_loader=provider_details_loader,
                installed_loader=installed_loader,
                paused_loader=paused_loader,
                storage_worker=storage_worker,
            )
            container.pack_start(self.compatibility_view, True, True, 0)
            self.add(container)
            self.connect("key-press-event", self._on_key_press)
            self.connect("destroy", self._on_destroy)
            self.compatibility_view.refresh()

        def _on_key_press(self, _widget, event) -> bool:
            if event.keyval == Gdk.KEY_Escape:
                self.destroy()
                return True
            if event.keyval == Gdk.KEY_r and (event.state & Gdk.ModifierType.CONTROL_MASK):
                self.compatibility_view.refresh(use_worker=False)
                return True
            return False

        def _on_destroy(self, *_):
            self.closed = True

    _GTK_CLASSES["ProviderCompatibilityView"] = ProviderCompatibilityView
    _GTK_CLASSES["ProviderCompatibilityDialog"] = ProviderCompatibilityDialog
    return _GTK_CLASSES


def show_provider_compatibility_dialog(
    parent,
    *,
    provider_details_loader: Callable[[], Mapping[str, str]] | None = None,
    installed_loader: Callable[[], Sequence[str] | None] | None = None,
    paused_loader: Callable[[], Sequence[str]] | None = None,
    storage_worker=None,
):
    """Open or focus the single ``ProviderCompatibilityDialog`` attached to ``parent``."""
    existing = getattr(parent, "compatibility_dialog", None)
    if existing is not None and not getattr(existing, "closed", True):
        existing.compatibility_view.refresh()
        existing.present()
        return existing
    dialog_cls = _build_gtk_classes()["ProviderCompatibilityDialog"]
    dialog = dialog_cls(
        parent,
        provider_details_loader=provider_details_loader,
        installed_loader=installed_loader,
        paused_loader=paused_loader,
        storage_worker=storage_worker,
    )
    dialog.show_all()
    if parent is not None:
        parent.compatibility_dialog = dialog
    return dialog


def __getattr__(name: str):
    if name in {"ProviderCompatibilityView", "ProviderCompatibilityDialog"}:
        return _build_gtk_classes()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CAPABILITY_COLUMNS",
    "ProviderCompatibilityRow",
    "build_compatibility_rows",
    "capability_cell_text",
    "compatibility_summary_text",
    "format_provider_detail_text",
    "show_provider_compatibility_dialog",
]
