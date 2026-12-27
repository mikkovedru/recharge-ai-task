"""GTK3 quota ping creation/editing dialog and inline target-panel group."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
import threading
import time

from gi.repository import Gdk, GLib, Gtk, Pango

from . import ping_delivery, tray_control
from .config import PROVIDER_LABELS, PROVIDER_SHORT_NAMES, PROVIDERS
from .model_options import (
    ANTIGRAVITY_QUOTA_GROUPS,
    STATIC_CHEAPEST_PING_MODELS,
    ModelCatalog,
    cheapest_ping_model,
    discover_models,
    filter_antigravity_models,
    provider_model_spec,
    validate_model_and_effort,
)
from .pings import (
    DEFAULT_DELAY_SECONDS,
    DEFAULT_MODE_COLORS,
    DEFAULT_PING_MESSAGE,
    PING_COLOR_PRESETS,
    PING_MODE_LABELS,
    QUOTA_TRACKED_PROVIDERS,
    WEEKDAY_NAMES,
    PingConfig,
    PingStore,
    contrast_foreground,
    evaluate_ping,
    format_countdown,
    next_active_start,
    next_specific_time,
    normalize_hex_color,
    resolve_display_color,
    _clamp_delay,
    _parse_hhmm,
)
from .status_display import TARGET_BORDER_BACKING, status_colors
from .targets import codex_home

_MODE_CHOICES: tuple[tuple[str, str, str], ...] = (
    (
        "auto_weekly",
        "Automatic weekly",
        "Fire shortly after the weekly quota window resets (or every 7 days for providers without shared quota)",
    ),
    (
        "auto_5h",
        "Automatic 5h",
        "Fire shortly after the 5-hour quota window resets, optionally limited to active hours",
    ),
    (
        "specific_time",
        "Specific time",
        "Fire on chosen days and wall-clock time (weekly, daily, or once)",
    ),
)

ANTIGRAVITY_BOTH_GROUPS = "both"

_ANTIGRAVITY_GROUPS_CREATE: tuple[tuple[str, str], ...] = (
    (ANTIGRAVITY_BOTH_GROUPS, "Both separately (Gemini + Anthropic / Claude)"),
    ("Gemini", "Google Gemini models"),
    ("Claude/GPT", "Anthropic / Claude & GPT models"),
    ("", "Any / Default (not recommended)"),
)

_ANTIGRAVITY_GROUPS_EDIT: tuple[tuple[str, str], ...] = (
    ("Gemini", "Google Gemini models"),
    ("Claude/GPT", "Anthropic / Claude & GPT models"),
    ("", "Any / Default"),
)

_ANTIGRAVITY_GROUPS = _ANTIGRAVITY_GROUPS_EDIT


def _default_model_label(provider: str) -> str:
    return "Provider default" if provider == "opencode" else "Auto cheapest (recommended)"


def _is_dark_widget(widget: Gtk.Widget | None) -> bool:
    if widget is None:
        return False
    return status_colors(widget)["success"] != "#137333"


def _hex_to_rgb_floats(hex_color: str) -> tuple[float, float, float]:
    norm = normalize_hex_color(hex_color)
    return (
        int(norm[1:3], 16) / 255.0,
        int(norm[3:5], 16) / 255.0,
        int(norm[5:7], 16) / 255.0,
    )


def _hex_to_rgba(hex_color: str, alpha: float = 1.0) -> Gdk.RGBA:
    r, g, b = _hex_to_rgb_floats(hex_color)
    return Gdk.RGBA(r, g, b, alpha)


def _rgba_to_hex(rgba: Gdk.RGBA) -> str:
    r = max(0, min(255, round(rgba.red * 255)))
    g = max(0, min(255, round(rgba.green * 255)))
    b = max(0, min(255, round(rgba.blue * 255)))
    return f"#{r:02x}{g:02x}{b:02x}"


def _color_css_class(hex_color: str) -> str:
    return "ping-color-" + normalize_hex_color(hex_color)[1:]


def _pad_two_digits(spin: Gtk.SpinButton) -> bool:
    spin.set_text(f"{spin.get_value_as_int():02d}")
    return True


def _make_padded_spin(low: int, high: int, value: int, tooltip: str) -> Gtk.SpinButton:
    spin = Gtk.SpinButton.new_with_range(low, high, 1)
    spin.set_digits(0)
    spin.set_numeric(True)
    spin.set_wrap(True)
    spin.set_width_chars(3)
    spin.set_value(value)
    spin.set_tooltip_text(tooltip)
    spin.connect("output", _pad_two_digits)
    return spin


def _draw_ping_stripe(
    cr,
    height: int,
    hex_color: str,
    *,
    inset: int = 3,
) -> None:
    """Paint a 4px left accent stripe with 1px dark keylines matching draw_target_border()."""
    y = inset
    stripe_height = max(0, height - 2 * inset)
    if stripe_height <= 0:
        return
    cr.save()
    br, bg, bb = _hex_to_rgb_floats(TARGET_BORDER_BACKING)
    cr.set_source_rgb(br, bg, bb)
    cr.rectangle(0, y, 6, stripe_height)
    cr.fill()
    fr, fg, fb = _hex_to_rgb_floats(hex_color)
    cr.set_source_rgb(fr, fg, fb)
    cr.rectangle(1, y, 4, stripe_height)
    cr.fill()
    cr.restore()


def _notify_tray_ping_sync() -> None:
    def _send() -> None:
        try:
            tray_control.request("ping_sync", timeout=2)
        except Exception:
            pass

    threading.Thread(target=_send, name="ping-sync-notify", daemon=True).start()


def _default_once_date(hour: int, minute: int, now_ts: float | None = None) -> str:
    now_dt = datetime.fromtimestamp(time.time() if now_ts is None else now_ts).astimezone()
    candidate = datetime(now_dt.year, now_dt.month, now_dt.day, hour, minute).astimezone()
    target_date = now_dt.date() if candidate > now_dt else (now_dt.date() + timedelta(days=1))
    return target_date.isoformat()


def _format_timestamp(ts: float | None) -> str:
    if ts is None:
        return "Never"
    return datetime.fromtimestamp(ts).astimezone().strftime("%a %Y-%m-%d %H:%M")


def _format_timestamp_short(ts: float) -> str:
    now_dt = datetime.fromtimestamp(time.time()).astimezone()
    dt = datetime.fromtimestamp(ts).astimezone()
    if dt.date() == now_dt.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%a %H:%M")


def _schedule_description(ping: PingConfig) -> str:
    if ping.mode == "auto_weekly":
        if ping.provider in QUOTA_TRACKED_PROVIDERS:
            return f"Automatic weekly (+{ping.delay_seconds}s after quota reset)"
        return f"Interval fallback: every 7 days (+{ping.delay_seconds}s)"
    if ping.mode == "auto_5h":
        base = (
            f"Automatic 5h (+{ping.delay_seconds}s after quota reset)"
            if ping.provider in QUOTA_TRACKED_PROVIDERS
            else f"Interval fallback: every 5 hours (+{ping.delay_seconds}s)"
        )
        if ping.active_hours_enabled:
            base += f" · Active hours {ping.active_start}–{ping.active_end}"
        return base
    if ping.schedule_kind == "daily":
        desc = f"Daily at {ping.time_of_day}"
    elif ping.schedule_kind == "once":
        desc = f"Once at {ping.once_at}"
    else:
        days = ", ".join(WEEKDAY_NAMES[d] for d in sorted(set(ping.weekdays)) if 0 <= d <= 6)
        desc = f"Weekly on {days or '—'} at {ping.time_of_day}"
    if ping.provider in QUOTA_TRACKED_PROVIDERS and ping.skip_if_active:
        desc += " · skip if quota timer active"
    return desc


def _ping_row_title(ping: PingConfig) -> str:
    short = PROVIDER_SHORT_NAMES.get(ping.provider, ping.provider)
    name = ping.display_name()
    if ping.label.strip():
        group = ping.quota_group.strip()
        if (
            ping.provider == "antigravity"
            and group
            and group.lower() not in ping.label.strip().lower()
        ):
            return f"{short} ({group}) · {name}"
        return f"{short} · {name}"
    return name


def _is_tray_unavailable_error(exc: Exception) -> bool:
    if isinstance(exc, OSError):
        return True
    msg = str(exc).lower()
    return (
        "unknown tray command" in msg
        or "unknown command" in msg
        or "not supported" in msg
    )


def _compute_post_ping_next_run(ping: PingConfig, result, done_ts: float) -> float | None:
    if result.ok:
        if ping.mode in ("auto_weekly", "auto_5h") and result.quota_resets_at:
            target = float(result.quota_resets_at + _clamp_delay(ping.delay_seconds))
            if ping.mode == "auto_5h" and ping.active_hours_enabled:
                target = next_active_start(target, ping.active_start, ping.active_end)
            return target
        updated = replace(ping, last_ping_at=done_ts, last_status=result.status, consecutive_errors=0)
        return evaluate_ping(updated, done_ts).next_run_at
    failed = replace(
        ping,
        last_ping_at=done_ts,
        last_status="error",
        consecutive_errors=ping.consecutive_errors + 1,
    )
    return evaluate_ping(failed, done_ts).next_run_at


class ConfirmDeleteDialog(Gtk.Dialog):
    """Keyboard-accessible confirmation dialog for deleting a quota ping."""

    def __init__(self, parent: Gtk.Widget | None, ping: PingConfig):
        toplevel = parent.get_toplevel() if parent is not None else None
        transient = toplevel if isinstance(toplevel, Gtk.Window) else None
        super().__init__(
            title="Delete quota ping",
            transient_for=transient,
            modal=True,
            destroy_with_parent=True,
        )
        self.set_resizable(False)
        self.cancel_button = self.add_button("Cancel", Gtk.ResponseType.CANCEL)
        self.delete_button = self.add_button("Delete", Gtk.ResponseType.OK)
        self.delete_button.get_style_context().add_class("destructive-action")
        self.cancel_button.set_tooltip_text("Keep this quota ping (Escape)")
        self.delete_button.set_tooltip_text("Permanently remove this quota ping (Enter)")
        self.set_default_response(Gtk.ResponseType.CANCEL)
        self.connect("key-press-event", self._on_key)

        content = self.get_content_area()
        content.set_spacing(8)
        content.set_border_width(14)
        heading = Gtk.Label(xalign=0)
        heading.set_markup(
            f"<b>Delete “{GLib.markup_escape_text(ping.display_name())}”?</b>"
        )
        heading.set_line_wrap(True)
        heading.set_max_width_chars(44)
        detail = Gtk.Label(
            label="This stops future scheduled pings for this rule. Existing chat targets and history are unchanged.",
            xalign=0,
        )
        detail.set_line_wrap(True)
        detail.set_max_width_chars(44)
        detail.get_style_context().add_class("dim-label")
        content.pack_start(heading, False, False, 0)
        content.pack_start(detail, False, False, 0)
        self.show_all()
        self.cancel_button.grab_focus()

    def _on_key(self, _widget, event) -> bool:
        if event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right) and not (
            event.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SHIFT_MASK)
        ):
            focused = self.get_focus()
            if focused is self.cancel_button and event.keyval == Gdk.KEY_Right:
                self.delete_button.grab_focus()
                return True
            if focused is self.delete_button and event.keyval == Gdk.KEY_Left:
                self.cancel_button.grab_focus()
                return True
        return False


class PingDialog(Gtk.Dialog):
    """Create or edit a lightweight quota ping schedule."""

    def __init__(
        self,
        parent: Gtk.Window | None,
        *,
        ping: PingConfig | None = None,
        provider: str = "codex",
        targets=(),
        quotas: dict | None = None,
        store: PingStore | None = None,
        on_saved=None,
    ):
        self.editing = ping is not None
        self._original_ping = ping
        self.store = store if store is not None else PingStore()
        self.on_saved = on_saved
        self.quotas = quotas or {}
        self.targets = tuple(targets)
        self.saved_ping: PingConfig | None = None
        self.saved_pings: tuple[PingConfig, ...] = ()
        self.closed = False
        self._updating_mode = False
        self._updating_color = False
        self._updating_model_controls = False
        self._current_provider: str | None = None
        self._model_context: tuple[str, str] | None = None
        self._model_load_gen = 0
        self._model_loading = False
        self._model_catalog: ModelCatalog | None = None
        self._raw_model_choices: tuple = ()
        self._model_choices: dict = {}
        self._model_display_to_id: dict[str, str] = {}
        self._model_id_to_display: dict[str, str] = {}
        self._provider_model_state: dict[str, tuple[str, str]] = {}
        self._pending_effort_restore = ""

        initial_provider = ping.provider if ping is not None else (provider if provider in PROVIDERS else "codex")
        initial_mode = ping.mode if ping is not None else "auto_weekly"
        self._selected_mode = initial_mode
        self._color_customized = ping is not None
        self._selected_color = (
            ping.effective_color()
            if ping is not None
            else DEFAULT_MODE_COLORS.get(initial_mode, "#1a73e8")
        )
        if ping is not None and (ping.model or ping.effort):
            self._provider_model_state[ping.provider] = (ping.model, ping.effort)

        super().__init__(
            title="Edit quota ping" if self.editing else "New quota ping",
            transient_for=parent,
            modal=True,
            destroy_with_parent=True,
        )
        self.set_default_size(560, 680)
        self.set_resizable(True)
        self.connect("destroy", self._destroyed)
        self.connect("key-press-event", self._on_key)

        self.css_provider = Gtk.CssProvider()
        self._css_palette = None
        self.get_style_context().add_provider_for_screen(
            self.get_screen(),
            self.css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2,
        )
        self.connect("style-updated", self._apply_css)

        self.cancel = self.add_button("Cancel", Gtk.ResponseType.CANCEL)
        self.save_button = self.add_button(
            "Save ping" if self.editing else "Create ping",
            Gtk.ResponseType.OK,
        )
        self.save_button.get_style_context().add_class("suggested-action")
        self.save_button.set_can_default(True)
        self.save_button.set_tooltip_text(
            ("Save changes to this quota ping" if self.editing else "Create and save this quota ping")
            + " (Ctrl+Enter)"
        )
        self.cancel.set_tooltip_text("Close without saving changes (Escape)")
        self.set_default_response(Gtk.ResponseType.OK)
        self.connect("response", self._response)

        content = self.get_content_area()
        content.set_spacing(8)
        content.set_border_width(12)

        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroller.set_shadow_type(Gtk.ShadowType.NONE)
        content.pack_start(self.scroller, True, True, 0)

        self.form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=4)
        self.scroller.add(self.form)
        viewport = self.scroller.get_child()
        if hasattr(viewport, "set_vscroll_policy"):
            viewport.set_vscroll_policy(Gtk.ScrollablePolicy.NATURAL)

        self._build_appearance_section(ping, initial_provider)
        self._build_schedule_section(ping)
        self._build_advanced_section(ping)

        # Keep preview visible below scrollable content or inside form bottom?
        # Inside the form directly beneath Schedule keeps it next to the fields
        # that change it; placing it in the dialog area guarantees visibility at narrow height.
        self._apply_css()
        self.show_all()
        self._sync_color_controls()
        self._set_mode(initial_mode, from_init=True)
        self._provider_changed()
        self._update_repeat_visibility()
        self._update_active_hours_sensitivity()
        self._validate()
        self.label_entry.grab_focus()

    def _section_frame(self, title: str) -> tuple[Gtk.Frame, Gtk.Box]:
        frame = Gtk.Frame()
        frame.get_style_context().add_class("ping-section-frame")
        label = Gtk.Label()
        label.set_markup(f"<b>{GLib.markup_escape_text(title)}</b>")
        label.set_margin_start(4)
        label.set_margin_end(4)
        frame.set_label_widget(label)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=10)
        frame.add(body)
        return frame, body

    def _build_appearance_section(self, ping: PingConfig | None, initial_provider: str) -> None:
        frame, body = self._section_frame("Provider & appearance")
        self.appearance_frame = frame

        grid = Gtk.Grid(column_spacing=8, row_spacing=8)
        provider_label = Gtk.Label.new_with_mnemonic("_Provider")
        provider_label.set_xalign(0)
        self.provider_combo = Gtk.ComboBoxText()
        self.provider_combo.set_hexpand(True)
        for key in PROVIDERS:
            self.provider_combo.append(key, PROVIDER_LABELS[key])
        self.provider_combo.set_active_id(initial_provider)
        self.provider_combo.set_tooltip_text("Select which provider CLI receives this lightweight ping")
        provider_label.set_mnemonic_widget(self.provider_combo)
        grid.attach(provider_label, 0, 0, 1, 1)
        grid.attach(self.provider_combo, 1, 0, 1, 1)

        label_lbl = Gtk.Label.new_with_mnemonic("_Label")
        label_lbl.set_xalign(0)
        self.label_entry = Gtk.Entry()
        self.label_entry.set_hexpand(True)
        self.label_entry.set_placeholder_text("e.g. Monday weekly anchor")
        self.label_entry.set_text(ping.label if ping is not None else "")
        self.label_entry.set_activates_default(True)
        self.label_entry.set_tooltip_text("Optional custom name shown in the Quota pings list")
        label_lbl.set_mnemonic_widget(self.label_entry)
        grid.attach(label_lbl, 0, 1, 1, 1)
        grid.attach(self.label_entry, 1, 1, 1, 1)

        color_lbl = Gtk.Label(label="Color", xalign=0)
        color_lbl.set_valign(Gtk.Align.CENTER)
        color_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        self.swatch_row = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=6,
            row_spacing=4,
            min_children_per_line=4,
            max_children_per_line=8,
            homogeneous=False,
        )
        self.swatch_row.get_style_context().add_class("ping-swatch-row")
        self.swatch_buttons: dict[str, Gtk.Button] = {}
        self._swatch_names: dict[str, str] = {}
        for preset_id, preset_name, light_hex, _dark_hex in PING_COLOR_PRESETS:
            norm = normalize_hex_color(light_hex)
            btn = Gtk.Button(label=" ")
            btn.set_size_request(28, 28)
            btn.set_can_default(False)
            btn.get_style_context().add_class("ping-swatch")
            btn.get_style_context().add_class(f"ping-swatch-{preset_id}")
            btn.set_tooltip_text(f"{preset_name} ({norm})")
            btn.get_accessible().set_name(f"Color preset: {preset_name}")
            btn.connect("clicked", self._swatch_clicked, norm)
            self.swatch_row.add(btn)
            btn.get_parent().set_can_focus(False)
            self.swatch_buttons[norm] = btn
            self._swatch_names[norm] = preset_name
        color_box.pack_start(self.swatch_row, False, False, 0)

        custom_row = Gtk.Box(spacing=6)
        custom_lbl = Gtk.Label(label="Custom…", xalign=0)
        self.color_button = Gtk.ColorButton()
        self.color_button.set_use_alpha(False)
        self.color_button.set_title("Choose custom ping color")
        self.color_button.set_tooltip_text("Pick any custom hex color for this ping's stripe and badge")
        self.color_button.get_accessible().set_name("Custom ping color")
        self.color_button.connect("color-set", self._custom_color_chosen)
        self.color_hex_label = Gtk.Label(xalign=0)
        self.color_hex_label.get_style_context().add_class("dim-label")
        self.color_hex_label.get_style_context().add_class("ping-hex-label")
        custom_row.pack_start(custom_lbl, False, False, 0)
        custom_row.pack_start(self.color_button, False, False, 0)
        custom_row.pack_start(self.color_hex_label, False, False, 0)
        color_box.pack_start(custom_row, False, False, 0)

        grid.attach(color_lbl, 0, 2, 1, 1)
        grid.attach(color_box, 1, 2, 1, 1)

        body.pack_start(grid, False, False, 0)
        self.form.pack_start(frame, False, False, 0)

        self.provider_combo.connect("changed", self._provider_changed)
        self.label_entry.connect("changed", self._validate)

    def _build_schedule_section(self, ping: PingConfig | None) -> None:
        frame, body = self._section_frame("Schedule")
        self.schedule_frame = frame

        # Linked 3-button segmented mode control
        mode_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        mode_bar.set_homogeneous(True)
        mode_bar.get_style_context().add_class("linked")
        mode_bar.get_style_context().add_class("ping-mode-group")
        self.mode_buttons: dict[str, Gtk.ToggleButton] = {}
        for mode_id, mode_label, mode_tip in _MODE_CHOICES:
            btn = Gtk.ToggleButton(label=mode_label)
            btn.get_style_context().add_class("ping-mode-btn")
            btn.set_tooltip_text(mode_tip)
            lbl = btn.get_child()
            if isinstance(lbl, Gtk.Label):
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
            btn.connect("toggled", self._mode_button_toggled, mode_id)
            mode_bar.pack_start(btn, True, True, 0)
            self.mode_buttons[mode_id] = btn
        body.pack_start(mode_bar, False, False, 0)

        # Explanation label for automatic modes
        self.auto_note = Gtk.Label(xalign=0)
        self.auto_note.set_line_wrap(True)
        self.auto_note.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.auto_note.set_width_chars(1)
        self.auto_note.get_style_context().add_class("dim-label")
        self.auto_note.set_no_show_all(True)
        body.pack_start(self.auto_note, False, False, 0)

        # Delay after reset row (for auto_weekly & auto_5h)
        self.delay_row = Gtk.Box(spacing=8)
        self.delay_row.set_no_show_all(True)
        delay_lbl = Gtk.Label.new_with_mnemonic("_Delay after reset (s)")
        delay_lbl.set_xalign(0)
        self.delay_spin = Gtk.SpinButton.new_with_range(0, 3600, 1)
        self.delay_spin.set_digits(0)
        self.delay_spin.set_numeric(True)
        self.delay_spin.set_width_chars(5)
        self.delay_spin.set_value(ping.delay_seconds if ping is not None else DEFAULT_DELAY_SECONDS)
        self.delay_spin.set_tooltip_text("Seconds to wait after quota reset before sending the ping (0–3600s)")
        self.delay_spin.connect("value-changed", self._validate)
        delay_lbl.set_mnemonic_widget(self.delay_spin)
        self.delay_row.pack_start(delay_lbl, False, False, 0)
        self.delay_row.pack_start(self.delay_spin, False, False, 0)
        delay_lbl.show()
        self.delay_spin.show()
        body.pack_start(self.delay_row, False, False, 0)

        # Active hours controls (for auto_5h)
        self.active_hours_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.active_hours_box.set_no_show_all(True)
        self.active_hours_check = Gtk.CheckButton(label="Only ping during active hours")
        self.active_hours_check.set_active(ping.active_hours_enabled if ping is not None else False)
        self.active_hours_check.set_tooltip_text(
            "Defer automatic 5-hour pings outside this local time window until active hours begin"
        )
        self.active_hours_check.connect("toggled", self._active_hours_toggled)
        self.active_hours_box.pack_start(self.active_hours_check, False, False, 0)

        start_h, start_m = _parse_hhmm(ping.active_start if ping is not None else "07:00")
        end_h, end_m = _parse_hhmm(ping.active_end if ping is not None else "23:00")
        self.active_hours_grid = Gtk.Box(spacing=6)
        self.active_hours_grid.set_margin_start(18)
        self.active_start_hour = _make_padded_spin(0, 23, start_h, "Active hours start hour (00–23)")
        self.active_start_min = _make_padded_spin(0, 59, start_m, "Active hours start minute (00–59)")
        self.active_end_hour = _make_padded_spin(0, 23, end_h, "Active hours end hour (00–23)")
        self.active_end_min = _make_padded_spin(0, 59, end_m, "Active hours end minute (00–59)")
        for spin in (self.active_start_hour, self.active_start_min, self.active_end_hour, self.active_end_min):
            spin.connect("value-changed", self._validate)
        start_time_box = Gtk.Box(spacing=2)
        start_time_box.pack_start(self.active_start_hour, False, False, 0)
        start_time_box.pack_start(Gtk.Label(label=":"), False, False, 0)
        start_time_box.pack_start(self.active_start_min, False, False, 0)
        end_time_box = Gtk.Box(spacing=2)
        end_time_box.pack_start(self.active_end_hour, False, False, 0)
        end_time_box.pack_start(Gtk.Label(label=":"), False, False, 0)
        end_time_box.pack_start(self.active_end_min, False, False, 0)
        self.active_hours_grid.pack_start(Gtk.Label(label="From"), False, False, 0)
        self.active_hours_grid.pack_start(start_time_box, False, False, 0)
        self.active_hours_grid.pack_start(Gtk.Label(label="to"), False, False, 0)
        self.active_hours_grid.pack_start(end_time_box, False, False, 0)
        self.active_hours_box.pack_start(self.active_hours_grid, False, False, 0)
        self.active_hours_check.show()
        self.active_hours_grid.show_all()
        body.pack_start(self.active_hours_box, False, False, 0)

        # Specific-time options
        self.specific_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.specific_box.set_no_show_all(True)

        repeat_row = Gtk.Box(spacing=8)
        repeat_lbl = Gtk.Label.new_with_mnemonic("_Repeat")
        repeat_lbl.set_xalign(0)
        self.repeat_combo = Gtk.ComboBoxText()
        self.repeat_combo.append("weekly", "Weekly")
        self.repeat_combo.append("daily", "Daily")
        self.repeat_combo.append("once", "Once")
        self.repeat_combo.set_active_id(ping.schedule_kind if ping is not None else "weekly")
        self.repeat_combo.set_tooltip_text("Choose whether this specific-time ping repeats weekly, daily, or runs once")
        self.repeat_combo.connect("changed", self._repeat_changed)
        repeat_lbl.set_mnemonic_widget(self.repeat_combo)
        repeat_row.pack_start(repeat_lbl, False, False, 0)
        repeat_row.pack_start(self.repeat_combo, False, False, 0)
        repeat_row.show_all()
        self.specific_box.pack_start(repeat_row, False, False, 0)

        self.weekdays_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.weekdays_box.set_no_show_all(True)
        wd_lbl = Gtk.Label(label="Days of week", xalign=0)
        wd_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        wd_bar.set_homogeneous(True)
        wd_bar.get_style_context().add_class("linked")
        wd_bar.get_style_context().add_class("ping-weekdays-group")
        initial_days = set(ping.weekdays) if ping is not None else {0}
        self.weekday_buttons: list[Gtk.ToggleButton] = []
        for idx, day_name in enumerate(WEEKDAY_NAMES):
            btn = Gtk.ToggleButton(label=day_name)
            btn.get_style_context().add_class("ping-weekday-btn")
            btn.set_active(idx in initial_days)
            btn.set_tooltip_text(f"Toggle {day_name}")
            btn.connect("toggled", self._validate)
            wd_bar.pack_start(btn, True, True, 0)
            self.weekday_buttons.append(btn)
        wd_lbl.show()
        wd_bar.show_all()
        self.weekdays_box.pack_start(wd_lbl, False, False, 0)
        self.weekdays_box.pack_start(wd_bar, False, False, 0)
        self.specific_box.pack_start(self.weekdays_box, False, False, 0)

        time_row = Gtk.Box(spacing=6)
        time_lbl = Gtk.Label(label="Time (24h)", xalign=0)
        initial_hhmm = ping.time_of_day if ping is not None else "08:00"
        if ping is not None and ping.schedule_kind == "once" and " " in ping.once_at:
            initial_hhmm = ping.once_at.split(" ", 1)[1].strip()
        time_h, time_m = _parse_hhmm(initial_hhmm)
        self.time_hour_spin = _make_padded_spin(0, 23, time_h, "Hour (00–23, local 24-hour time)")
        self.time_min_spin = _make_padded_spin(0, 59, time_m, "Minute (00–59)")
        self.time_hour_spin.connect("value-changed", self._validate)
        self.time_min_spin.connect("value-changed", self._validate)
        time_row.pack_start(time_lbl, False, False, 0)
        time_row.pack_start(self.time_hour_spin, False, False, 0)
        time_row.pack_start(Gtk.Label(label=":"), False, False, 0)
        time_row.pack_start(self.time_min_spin, False, False, 0)
        time_row.show_all()
        self.specific_box.pack_start(time_row, False, False, 0)

        self.once_date_box = Gtk.Box(spacing=8)
        self.once_date_box.set_no_show_all(True)
        date_lbl = Gtk.Label.new_with_mnemonic("_Date (YYYY-MM-DD)")
        date_lbl.set_xalign(0)
        self.once_date_entry = Gtk.Entry()
        self.once_date_entry.set_placeholder_text("YYYY-MM-DD")
        self.once_date_entry.set_width_chars(12)
        self.once_date_entry.set_activates_default(True)
        if ping is not None and ping.once_at and " " in ping.once_at:
            initial_date = ping.once_at.split(" ", 1)[0].strip()
        else:
            initial_date = _default_once_date(time_h, time_m)
        self.once_date_entry.set_text(initial_date)
        self.once_date_entry.set_tooltip_text("One-time ping date in local YYYY-MM-DD format")
        self.once_date_entry.connect("changed", self._validate)
        date_lbl.set_mnemonic_widget(self.once_date_entry)
        date_lbl.show()
        self.once_date_entry.show()
        self.once_date_box.pack_start(date_lbl, False, False, 0)
        self.once_date_box.pack_start(self.once_date_entry, False, False, 0)
        self.specific_box.pack_start(self.once_date_box, False, False, 0)

        # Default UNCHECKED on create per spec
        self.skip_active_check = Gtk.CheckButton(label="Skip if quota timer is already active")
        self.skip_active_check.set_active(ping.skip_if_active if ping is not None else False)
        self.skip_active_check.set_tooltip_text(
            "Do not send this scheduled ping if the provider's quota window is already counting down"
        )
        self.skip_active_check.set_no_show_all(True)
        self.skip_active_check.connect("toggled", self._validate)
        self.specific_box.pack_start(self.skip_active_check, False, False, 0)

        body.pack_start(self.specific_box, False, False, 0)

        # Antigravity quota pool selector (all 3 modes when provider == antigravity)
        self.quota_group_box = Gtk.Box(spacing=8)
        self.quota_group_box.set_no_show_all(True)
        qg_lbl = Gtk.Label(label="Antigravity quota pool", xalign=0)
        self.quota_group_combo = Gtk.ComboBoxText()
        group_choices = _ANTIGRAVITY_GROUPS_EDIT if self.editing else _ANTIGRAVITY_GROUPS_CREATE
        for gid, glabel in group_choices:
            self.quota_group_combo.append(gid, glabel)
        self.quota_group_combo.set_active_id(ping.quota_group if ping is not None else ANTIGRAVITY_BOTH_GROUPS)
        if self.quota_group_combo.get_active_id() is None:
            self.quota_group_combo.set_active_id("")
        self.quota_group_combo.set_tooltip_text(
            "Antigravity tracks Google Gemini and Anthropic/Claude 5h/weekly limits separately; "
            "pick one pool or create separate pings for both."
        )
        self.quota_group_combo.connect("changed", self._quota_group_changed)
        qg_lbl.show()
        self.quota_group_combo.show()
        self.quota_group_box.pack_start(qg_lbl, False, False, 0)
        self.quota_group_box.pack_start(self.quota_group_combo, False, False, 0)
        body.pack_start(self.quota_group_box, False, False, 0)

        # Live preview banner
        self.preview_box = Gtk.Box(spacing=8)
        self.preview_box.get_style_context().add_class("ping-preview-banner")
        self.preview_icon = Gtk.Image.new_from_icon_name("alarm-symbolic", Gtk.IconSize.BUTTON)
        self.preview_label = Gtk.Label(xalign=0, hexpand=True)
        self.preview_label.set_line_wrap(True)
        self.preview_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.preview_label.set_width_chars(1)
        self.preview_box.pack_start(self.preview_icon, False, False, 0)
        self.preview_box.pack_start(self.preview_label, True, True, 0)
        body.pack_start(self.preview_box, False, False, 0)

        self.form.pack_start(frame, False, False, 0)

    def _build_advanced_section(self, ping: PingConfig | None) -> None:
        customized = bool(
            ping is not None
            and (
                ping.message != DEFAULT_PING_MESSAGE
                or ping.model
                or ping.effort
                or ping.profile
                or not ping.enabled
            )
        )
        self.advanced_expander = Gtk.Expander(label="Delivery & model options")
        self.advanced_expander.set_expanded(customized)

        frame = Gtk.Frame()
        frame.get_style_context().add_class("ping-section-frame")
        grid = Gtk.Grid(column_spacing=8, row_spacing=8, margin=10)
        frame.add(grid)

        msg_lbl = Gtk.Label.new_with_mnemonic("_Ping message")
        msg_lbl.set_xalign(0)
        self.message_entry = Gtk.Entry()
        self.message_entry.set_hexpand(True)
        self.message_entry.set_text(ping.message if ping is not None else DEFAULT_PING_MESSAGE)
        self.message_entry.set_activates_default(True)
        self.message_entry.set_tooltip_text(
            "Short prompt sent headlessly to start the quota timer. Keep it minimal to minimize token cost."
        )
        self.message_entry.connect("changed", self._validate)
        msg_lbl.set_mnemonic_widget(self.message_entry)
        grid.attach(msg_lbl, 0, 0, 1, 1)
        grid.attach(self.message_entry, 1, 0, 1, 1)

        self.model_label = Gtk.Label.new_with_mnemonic("_Model")
        self.model_label.set_xalign(0)
        self.model_combo = Gtk.ComboBoxText.new_with_entry()
        self.model_combo.set_hexpand(True)
        for renderer in self.model_combo.get_cells():
            renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            renderer.set_property("max-width-chars", 42)
        self.model_combo.get_child().set_activates_default(True)
        self.model_combo.get_child().set_tooltip_text(
            "Select a model or enter a raw model ID; leave empty for provider default"
        )
        self.model_label.set_mnemonic_widget(self.model_combo.get_child())
        self.model_spinner = Gtk.Spinner()
        self.model_spinner.set_no_show_all(True)
        self.model_refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        self.model_refresh.set_tooltip_text("Refresh available models for the selected provider")
        self.model_refresh.get_accessible().set_name("Refresh models")
        self.model_refresh.connect("clicked", self._refresh_models)
        model_row = Gtk.Box(spacing=6, hexpand=True)
        model_row.pack_start(self.model_combo, True, True, 0)
        model_row.pack_start(self.model_spinner, False, False, 0)
        model_row.pack_start(self.model_refresh, False, False, 0)
        grid.attach(self.model_label, 0, 1, 1, 1)
        grid.attach(model_row, 1, 1, 1, 1)

        self.effort_label = Gtk.Label.new_with_mnemonic("_Effort")
        self.effort_label.set_xalign(0)
        self.effort_combo = Gtk.ComboBoxText()
        self.effort_combo.set_hexpand(True)
        self.effort_combo.set_no_show_all(True)
        self.effort_entry = Gtk.ComboBoxText.new_with_entry()
        self.effort_entry.set_hexpand(True)
        self.effort_entry.set_no_show_all(True)
        self.effort_entry.get_child().set_activates_default(True)
        effort_row = Gtk.Box(spacing=6, hexpand=True)
        effort_row.pack_start(self.effort_combo, True, True, 0)
        effort_row.pack_start(self.effort_entry, True, True, 0)
        grid.attach(self.effort_label, 0, 2, 1, 1)
        grid.attach(effort_row, 1, 2, 1, 1)

        self.model_note = Gtk.Label(xalign=0, hexpand=True)
        self.model_note.get_style_context().add_class("dim-label")
        self.model_note.set_line_wrap(True)
        self.model_note.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.model_note.set_width_chars(1)
        grid.attach(self.model_note, 0, 3, 2, 1)

        # Profile selector (Codex discovered profiles / Claude config dir)
        self.profile_box = Gtk.Box(spacing=8)
        self.profile_box.set_no_show_all(True)
        self.profile_label = Gtk.Label(label="Codex profile", xalign=0)
        self.profile_combo = Gtk.ComboBoxText.new_with_entry()
        self.profile_combo.set_hexpand(True)
        self.profile_combo.set_no_show_all(True)
        self.profile_combo.get_child().set_activates_default(True)
        profiles = sorted(
            {
                str(codex_home()),
                *(
                    target.instance
                    for target in self.targets
                    if target.provider == "codex" and target.kind == "thread" and target.instance
                ),
            }
        )
        self.profile_combo.append_text("")
        for path in profiles:
            self.profile_combo.append_text(path)
        self.profile_entry = Gtk.Entry()
        self.profile_entry.set_hexpand(True)
        self.profile_entry.set_no_show_all(True)
        self.profile_entry.set_placeholder_text("Optional CLAUDE_CONFIG_DIR path")
        self.profile_entry.set_activates_default(True)
        if ping is not None and ping.provider == "codex":
            self.profile_combo.get_child().set_text(ping.profile)
        elif ping is not None and ping.provider == "claude":
            self.profile_entry.set_text(ping.profile)
        self.profile_label.show()
        self.profile_box.pack_start(self.profile_label, False, False, 0)
        self.profile_box.pack_start(self.profile_combo, True, True, 0)
        self.profile_box.pack_start(self.profile_entry, True, True, 0)
        grid.attach(self.profile_box, 0, 4, 2, 1)

        self.enabled_check = Gtk.CheckButton(label="Start enabled (On)")
        self.enabled_check.set_active(ping.enabled if ping is not None else True)
        self.enabled_check.set_tooltip_text("When checked, this ping runs automatically on its schedule")
        self.enabled_check.connect("toggled", self._validate)
        grid.attach(self.enabled_check, 0, 5, 2, 1)

        self.model_combo.get_child().connect("changed", self._model_changed)
        self.effort_combo.connect("changed", self._effort_changed)
        self.effort_entry.get_child().connect("changed", self._effort_changed)
        self.profile_combo.get_child().connect("changed", self._profile_changed)
        self.profile_entry.connect("changed", self._validate)

        self.advanced_expander.add(frame)
        self.form.pack_start(self.advanced_expander, False, False, 0)

    def _apply_css(self, *_):
        dark = _is_dark_widget(self)
        palette = (dark, self._selected_color)
        if palette == self._css_palette:
            return
        self._css_palette = palette
        accent = resolve_display_color(self._selected_color, dark=dark)
        accent_fg = contrast_foreground(accent)
        ar, ag, ab = _hex_to_rgb_floats(accent)
        tint_alpha = 0.16 if dark else 0.09
        border_col = "rgba(255,255,255,0.22)" if dark else "rgba(0,0,0,0.20)"
        checked_active_ring = "#ffffff" if dark else "#111111"
        err_bg = "#3a1d1d" if dark else "#fdeeee"
        err_fg = "#ffdad6" if dark else "#410e0b"
        err_border = "#ff8a80" if dark else "#b3261e"
        mode_active_bg = "#64b5f6" if dark else "#0b57d0"
        mode_active_fg = "#0d1f33" if dark else "#ffffff"

        rules = [
            f".ping-section-frame > border {{ border: 1px solid {border_col}; border-radius: 6px; }}",
            ".ping-swatch { background-image: none; min-width: 28px; min-height: 28px; padding: 0; border-radius: 5px; border: 2px solid transparent; transition: none; }",
            f".ping-swatch:hover {{ border-color: {'rgba(255,255,255,0.7)' if dark else 'rgba(0,0,0,0.55)'}; }}",
            f".ping-swatch.ping-swatch-active {{ border: 2px solid {checked_active_ring}; box-shadow: 0 0 0 1px {'#111111' if dark else '#ffffff'}; font-weight: bold; }}",
            ".ping-swatch-row flowboxchild { padding: 0; }",
            ".ping-mode-btn { padding: 5px 8px; min-width: 0; }",
            f".ping-mode-btn:checked {{ background-image: none; background-color: {mode_active_bg}; color: {mode_active_fg}; border-color: {mode_active_bg}; font-weight: bold; }}",
            f".ping-mode-btn:checked label {{ color: {mode_active_fg}; opacity: 1; }}",
            ".ping-weekday-btn { padding: 4px 4px; min-width: 0; }",
            f".ping-weekday-btn:checked {{ background-image: none; background-color: {accent}; color: {accent_fg}; border-color: {accent}; font-weight: bold; }}",
            f".ping-weekday-btn:checked label {{ color: {accent_fg}; opacity: 1; }}",
            f".ping-preview-banner {{ background-color: rgba({round(ar*255)}, {round(ag*255)}, {round(ab*255)}, {tint_alpha}); border-left: 4px solid {accent}; border-radius: 4px; padding: 8px 10px; }}",
            f".ping-preview-banner.ping-preview-error {{ background-color: {err_bg}; border-left: 4px solid {err_border}; color: {err_fg}; }}",
            f".ping-preview-banner.ping-preview-error label {{ color: {err_fg}; }}",
            ".ping-hex-label { font-family: monospace; }",
        ]
        for preset_id, _name, light_hex, _dark_hex in PING_COLOR_PRESETS:
            disp = resolve_display_color(light_hex, dark=dark)
            fg = contrast_foreground(disp)
            rules.append(
                f"button.ping-swatch-{preset_id} {{ background-image: none; background-color: {disp}; color: {fg}; }}"
            )
            rules.append(
                f"button.ping-swatch-{preset_id} label {{ color: {fg}; font-weight: bold; }}"
            )
        self.css_provider.load_from_data("\n".join(rules).encode("utf-8"))

    def _sync_color_controls(self) -> None:
        if self._updating_color:
            return
        self._updating_color = True
        try:
            norm = normalize_hex_color(self._selected_color)
            self._selected_color = norm
            dark = _is_dark_widget(self)
            matched_preset = None
            for _pid, _pname, light_hex, dark_hex in PING_COLOR_PRESETS:
                if norm in (normalize_hex_color(light_hex), normalize_hex_color(dark_hex)):
                    matched_preset = normalize_hex_color(light_hex)
                    break
            for preset_hex, btn in self.swatch_buttons.items():
                ctx = btn.get_style_context()
                is_active = matched_preset == preset_hex
                if is_active:
                    ctx.add_class("ping-swatch-active")
                    btn.set_label("✓")
                else:
                    ctx.remove_class("ping-swatch-active")
                    btn.set_label(" ")
            display_hex = resolve_display_color(norm, dark=dark)
            self.color_button.set_rgba(_hex_to_rgba(norm))
            self.color_hex_label.set_text(
                f"{norm} (theme: {display_hex})" if display_hex != norm else norm
            )
            self._css_palette = None
            self._apply_css()
        finally:
            self._updating_color = False

    def select_color(self, hex_color: str, *, mark_customized: bool = True) -> None:
        if mark_customized:
            self._color_customized = True
        self._selected_color = normalize_hex_color(hex_color)
        self._sync_color_controls()
        self._validate()

    def _swatch_clicked(self, _btn, hex_color: str) -> None:
        self.select_color(hex_color, mark_customized=True)

    def _custom_color_chosen(self, color_btn: Gtk.ColorButton) -> None:
        if self._updating_color:
            return
        self.select_color(_rgba_to_hex(color_btn.get_rgba()), mark_customized=True)

    def _mode_button_toggled(self, btn: Gtk.ToggleButton, mode_id: str) -> None:
        if self._updating_mode:
            return
        if not btn.get_active():
            if self._selected_mode == mode_id:
                self._updating_mode = True
                try:
                    btn.set_active(True)
                finally:
                    self._updating_mode = False
            return
        self._set_mode(mode_id)

    def _set_mode(self, mode_id: str, *, from_init: bool = False) -> None:
        self._updating_mode = True
        try:
            self._selected_mode = mode_id
            for key, btn in self.mode_buttons.items():
                btn.set_active(key == mode_id)
        finally:
            self._updating_mode = False
        if not from_init and not self._color_customized and not self.editing:
            self._selected_color = DEFAULT_MODE_COLORS.get(mode_id, "#1a73e8")
            self._sync_color_controls()
        self._update_mode_visibility()
        self._validate()

    def _update_mode_visibility(self) -> None:
        mode = self._selected_mode
        provider = self.provider_combo.get_active_id() or "codex"
        tracked = provider in QUOTA_TRACKED_PROVIDERS
        is_auto = mode in ("auto_weekly", "auto_5h")
        self.auto_note.set_visible(is_auto)
        if mode == "auto_weekly":
            self.auto_note.set_text(
                "Pings shortly after the weekly quota window resets to start the next cycle."
                if tracked
                else "Interval fallback (every 7 days) — this provider has no shared quota timer."
            )
        elif mode == "auto_5h":
            self.auto_note.set_text(
                "Pings shortly after the 5-hour quota window resets to keep the window rolling."
                if tracked
                else "Interval fallback (every 5 hours) — this provider has no shared quota timer."
            )
        self.delay_row.set_visible(is_auto)
        self.active_hours_box.set_visible(mode == "auto_5h")
        self.specific_box.set_visible(mode == "specific_time")
        self.quota_group_box.set_visible(provider == "antigravity")
        self.skip_active_check.set_visible(tracked)
        self.skip_active_check.set_sensitive(tracked)

    def _repeat_changed(self, *_):
        self._update_repeat_visibility()
        self._validate()

    def _update_repeat_visibility(self) -> None:
        kind = self.repeat_combo.get_active_id() or "weekly"
        self.weekdays_box.set_visible(kind == "weekly")
        self.once_date_box.set_visible(kind == "once")

    def _active_hours_toggled(self, *_):
        self._update_active_hours_sensitivity()
        self._validate()

    def _update_active_hours_sensitivity(self) -> None:
        self.active_hours_grid.set_sensitive(self.active_hours_check.get_active())

    def _is_antigravity_both(self) -> bool:
        return (
            (self.provider_combo.get_active_id() or "") == "antigravity"
            and not self.editing
            and (self.quota_group_combo.get_active_id() or "") == ANTIGRAVITY_BOTH_GROUPS
        )

    def _filtered_model_choices(self, provider: str, choices):
        if provider == "antigravity":
            group = self.quota_group_combo.get_active_id() or ""
            if group in ANTIGRAVITY_QUOTA_GROUPS:
                return filter_antigravity_models(choices, group)
        return tuple(choices)

    def _sync_model_combo_sensitivity(self) -> None:
        provider = self.provider_combo.get_active_id() or "codex"
        if self._is_antigravity_both():
            self.model_combo.set_sensitive(False)
            tip = (
                "Each pool uses its own cheapest model automatically. "
                "Choose a single Antigravity quota pool above to override the model."
            )
        else:
            self.model_combo.set_sensitive(True)
            tip = (
                "Select a model or enter a raw model ID; leave empty for provider default"
                if provider == "opencode"
                else "Select a model or enter a raw model ID; leave empty for automatic cheapest ping model"
            )
        self.model_combo.set_tooltip_text(tip)
        self.model_combo.get_child().set_tooltip_text(tip)

    def _selected_model(self) -> str:
        if self._is_antigravity_both():
            return ""
        raw = self.model_combo.get_child().get_text().strip()
        if not raw or raw in ("Provider default", "Auto cheapest (recommended)"):
            return ""
        return self._model_display_to_id.get(raw, raw)

    def _selected_model_choice(self):
        model_id = self._selected_model()
        return self._model_choices.get(model_id) if model_id else None

    def _selected_effort(self) -> str:
        provider = self.provider_combo.get_active_id() or "codex"
        spec = provider_model_spec(provider)
        if not spec.effort_supported:
            return ""
        if spec.effort_editable:
            raw = self.effort_entry.get_child().get_text().strip()
            return "" if raw == "Provider default" else raw
        return self.effort_combo.get_active_id() or ""

    def _selected_profile(self) -> str:
        provider = self.provider_combo.get_active_id() or "codex"
        if provider == "codex":
            return self.profile_combo.get_child().get_text().strip()
        if provider == "claude":
            return self.profile_entry.get_text().strip()
        return ""

    def _populate_model_choices(self, choices, selected_model: str = "") -> None:
        provider = self.provider_combo.get_active_id() or "codex"
        filtered = self._filtered_model_choices(provider, choices)
        default_label = _default_model_label(provider)
        prev = self._updating_model_controls
        self._updating_model_controls = True
        try:
            self._model_choices = {}
            self._model_display_to_id = {
                "Provider default": "",
                "Auto cheapest (recommended)": "",
            }
            self._model_id_to_display = {}
            self.model_combo.remove_all()
            self.model_combo.append("", default_label)
            for choice in filtered:
                if not choice.id or choice.id in self._model_choices:
                    continue
                display = (
                    f"{choice.label} — {choice.id}"
                    if choice.label and choice.label != choice.id
                    else choice.id
                )
                self._model_choices[choice.id] = choice
                self._model_display_to_id[display] = choice.id
                self._model_id_to_display[choice.id] = display
                self.model_combo.append(choice.id, display)
            if not selected_model:
                self.model_combo.get_child().set_text("")
            elif selected_model in self._model_id_to_display:
                self.model_combo.set_active_id(selected_model)
            else:
                self.model_combo.get_child().set_text(selected_model)
        finally:
            self._updating_model_controls = prev

    def _sync_effort_sensitivity(self, spec) -> None:
        if not spec.effort_editable:
            return
        model_val = self._selected_model()
        effort_val = self._selected_effort()
        enabled = (not spec.effort_requires_model) or bool(model_val) or bool(effort_val)
        self.effort_entry.set_sensitive(enabled)

    def _sync_effort_controls(self, *, preserve_effort: str = "", reset_editable: bool = False) -> None:
        provider = self.provider_combo.get_active_id() or "codex"
        spec = provider_model_spec(provider)
        prev = self._updating_model_controls
        self._updating_model_controls = True
        try:
            self.effort_label.set_text_with_mnemonic(spec.effort_label)
            self.effort_combo.set_visible(not spec.effort_editable)
            self.effort_entry.set_visible(spec.effort_editable)
            if spec.effort_editable:
                self.effort_label.set_mnemonic_widget(self.effort_entry.get_child())
                if reset_editable:
                    self.effort_entry.remove_all()
                    self.effort_entry.append("", "Provider default")
                    for effort in spec.default_efforts:
                        self.effort_entry.append(effort, effort)
                    self.effort_entry.get_child().set_placeholder_text(spec.effort_placeholder)
                    self.effort_entry.get_child().set_text(preserve_effort)
                self._sync_effort_sensitivity(spec)
                return
            self.effort_label.set_mnemonic_widget(self.effort_combo)
            self.effort_combo.remove_all()
            if not spec.effort_supported:
                self.effort_combo.append("", "Not supported by Gemini CLI")
                self.effort_combo.set_active_id("")
                self.effort_combo.set_sensitive(False)
                self.effort_combo.set_tooltip_text(
                    "Gemini CLI has no CLI effort/thinking flag; configure thinkingConfig via modelConfigs.customAliases."
                )
                return
            if provider == "codex":
                choice = self._selected_model_choice()
                efforts = choice.efforts if (choice and choice.efforts) else spec.default_efforts
                default_label = "Auto lowest" if (choice and choice.efforts) else "Auto lowest (low)"
            elif provider == "muse":
                efforts = spec.default_efforts
                default_label = "Auto lowest (none)"
            elif provider in ("claude", "antigravity"):
                efforts = spec.default_efforts
                default_label = "Auto lowest (low)"
            else:
                efforts = spec.default_efforts
                default_label = "Auto lowest"
            self.effort_combo.append("", default_label)
            for effort in efforts:
                self.effort_combo.append(effort, effort)
            self.effort_combo.set_active_id(preserve_effort if preserve_effort in efforts else "")
            self.effort_combo.set_sensitive(True)
            self.effort_combo.set_tooltip_text(
                "Reasoning effort for the ping (leave on Auto lowest for minimal CLI defaults)"
            )
        finally:
            self._updating_model_controls = prev

    def _update_model_note(self) -> None:
        provider = self.provider_combo.get_active_id() or "codex"
        parts: list[str] = []
        if self._model_loading:
            parts.append("Loading available models…")
        else:
            models = (
                self._model_catalog.models
                if (self._model_catalog is not None and self._model_catalog.provider == provider)
                else self._raw_model_choices
            )
            if provider == "claude":
                parts.append(
                    f"Auto cheapest model: {STATIC_CHEAPEST_PING_MODELS['claude']} "
                    "(override above to pin another model)."
                )
            elif provider == "gemini":
                parts.append(
                    f"Auto cheapest model: {STATIC_CHEAPEST_PING_MODELS['gemini']} "
                    "(falls back to provider default if unsupported)."
                )
            elif provider == "antigravity":
                if self._is_antigravity_both():
                    if models:
                        resolved = []
                        missing = []
                        for grp in ANTIGRAVITY_QUOTA_GROUPS:
                            best = cheapest_ping_model("antigravity", models, quota_group=grp)
                            if best:
                                resolved.append(f"{grp} → {best}")
                            else:
                                missing.append(grp)
                        if resolved and not missing:
                            parts.append(
                                f"Creates 2 separate pings — auto cheapest: {', '.join(resolved)}."
                            )
                        elif resolved:
                            parts.append(
                                f"Creates 2 separate pings — auto cheapest: {', '.join(resolved)}; "
                                f"no model matched {', '.join(missing)}."
                            )
                        else:
                            parts.append(
                                "Creates 2 separate pings (Gemini + Claude/GPT), "
                                "each using its own cheapest available model."
                            )
                    else:
                        parts.append(
                            "Creates 2 separate pings (Gemini + Claude/GPT), "
                            "each using its own cheapest available model."
                        )
                else:
                    group = self.quota_group_combo.get_active_id() or ""
                    if group in ANTIGRAVITY_QUOTA_GROUPS:
                        best = cheapest_ping_model("antigravity", models, quota_group=group) if models else ""
                        if best:
                            parts.append(f"Auto cheapest model for {group}: {best}.")
                        else:
                            parts.append(
                                f"Auto-selects the cheapest {group} model via agy models; "
                                "enter a model ID manually if discovery is unavailable."
                            )
                    else:
                        best = cheapest_ping_model("antigravity", models) if models else ""
                        if best:
                            parts.append(f"Auto cheapest model: {best}.")
                        else:
                            parts.append(
                                "Leave Model empty to auto-select the cheapest available model when discovered."
                            )
            elif provider in ("codex", "muse"):
                best = cheapest_ping_model(provider, models) if models else ""
                if best:
                    parts.append(f"Auto cheapest model: {best}.")
                else:
                    parts.append(
                        "Leave Model empty to auto-select the cheapest available model when discovered."
                    )
            else:
                parts.append(
                    "Leave model and effort on Provider default to use the CLI's default lightweight settings."
                )
            if (
                self._model_catalog is not None
                and self._model_catalog.provider == provider
                and self._model_catalog.note
            ):
                parts.append(self._model_catalog.note)
        self.model_note.set_text("\n".join(parts))

    def _quota_group_changed(self, *_):
        if self.closed:
            return
        if (self.provider_combo.get_active_id() or "") == "antigravity":
            current_model = self._selected_model()
            self._populate_model_choices(self._raw_model_choices, selected_model=current_model)
            self._sync_model_combo_sensitivity()
            self._update_model_note()
        self._validate()

    def _model_changed(self, *_):
        if self._updating_model_controls:
            return
        provider = self.provider_combo.get_active_id() or "codex"
        spec = provider_model_spec(provider)
        if provider == "codex":
            self._sync_effort_controls(preserve_effort=self._selected_effort())
        elif spec.effort_requires_model:
            self._sync_effort_sensitivity(spec)
        self._validate()

    def _effort_changed(self, *_):
        if self._updating_model_controls:
            return
        self._pending_effort_restore = ""
        spec = provider_model_spec(self.provider_combo.get_active_id() or "codex")
        if spec.effort_requires_model:
            self._sync_effort_sensitivity(spec)
        self._validate()

    def _profile_changed(self, *_):
        if (self.provider_combo.get_active_id() or "") == "codex":
            context = ("codex", self.profile_combo.get_child().get_text().strip())
            if context != self._model_context:
                self._refresh_models()
        self._validate()

    def _refresh_models(self, *_):
        provider = self.provider_combo.get_active_id()
        if not provider or self.closed:
            return
        profile = self.profile_combo.get_child().get_text().strip() if provider == "codex" else ""
        self._model_context = (provider, profile)
        self._model_load_gen += 1
        generation = self._model_load_gen
        self._model_loading = True
        self._model_catalog = None
        self.model_spinner.set_visible(True)
        self.model_spinner.start()
        self._update_model_note()

        def work():
            try:
                catalog = discover_models(provider, profile=profile)
            except Exception as exc:
                spec = provider_model_spec(provider)
                detail = " ".join(str(exc).split())[:200] or f"Could not list models for {provider}."
                catalog = ModelCatalog(provider, spec.fallback_models, "unavailable", note=detail)
            if not self.closed:
                GLib.idle_add(self._apply_model_catalog, generation, catalog)

        threading.Thread(target=work, name="ping-model-discover", daemon=True).start()

    def _apply_model_catalog(self, generation: int, catalog: ModelCatalog) -> bool:
        if self.closed or generation != self._model_load_gen:
            return False
        self._model_loading = False
        self.model_spinner.stop()
        self.model_spinner.set_visible(False)
        self._model_catalog = catalog
        self._raw_model_choices = tuple(catalog.models)
        current_model = self._selected_model()
        current_effort = self._pending_effort_restore or self._selected_effort()
        self._pending_effort_restore = ""
        self._populate_model_choices(self._raw_model_choices, selected_model=current_model)
        self._sync_model_combo_sensitivity()
        spec = provider_model_spec(self.provider_combo.get_active_id() or "codex")
        if spec.effort_editable:
            self._sync_effort_sensitivity(spec)
        else:
            self._sync_effort_controls(preserve_effort=current_effort)
        self._update_model_note()
        self._validate()
        return False

    def _provider_changed(self, *_):
        if self._current_provider is not None:
            self._provider_model_state[self._current_provider] = (
                self._selected_model(),
                self._selected_effort(),
            )
        provider = self.provider_combo.get_active_id() or "codex"
        self._current_provider = provider
        spec = provider_model_spec(provider)
        saved_model, saved_effort = self._provider_model_state.get(provider, ("", ""))
        self._pending_effort_restore = (
            saved_effort if (spec.effort_supported and not spec.effort_editable) else ""
        )

        show_profile = provider in ("codex", "claude")
        self.profile_box.set_visible(show_profile)
        self.profile_combo.set_visible(provider == "codex")
        self.profile_entry.set_visible(provider == "claude")
        if provider == "codex":
            self.profile_label.set_text("Codex profile")
        elif provider == "claude":
            self.profile_label.set_text("Claude config dir")

        self.model_combo.get_child().set_placeholder_text(spec.model_placeholder)
        self._raw_model_choices = tuple(spec.fallback_models)
        self._populate_model_choices(self._raw_model_choices, selected_model=saved_model)
        self._sync_model_combo_sensitivity()
        self._sync_effort_controls(preserve_effort=saved_effort, reset_editable=True)
        self._update_mode_visibility()
        self._refresh_models()
        self._validate()

    def _build_single_ping(
        self,
        *,
        quota_group: str | None = None,
        force_model: str | None = None,
        label_override: str | None = None,
    ) -> PingConfig:
        provider = self.provider_combo.get_active_id() or "codex"
        mode = self._selected_mode
        repeat_kind = self.repeat_combo.get_active_id() or "weekly"
        self.time_hour_spin.update()
        self.time_min_spin.update()
        self.delay_spin.update()
        self.active_start_hour.update()
        self.active_start_min.update()
        self.active_end_hour.update()
        self.active_end_min.update()
        time_hhmm = f"{self.time_hour_spin.get_value_as_int():02d}:{self.time_min_spin.get_value_as_int():02d}"
        active_start = f"{self.active_start_hour.get_value_as_int():02d}:{self.active_start_min.get_value_as_int():02d}"
        active_end = f"{self.active_end_hour.get_value_as_int():02d}:{self.active_end_min.get_value_as_int():02d}"
        weekdays = tuple(idx for idx, btn in enumerate(self.weekday_buttons) if btn.get_active())
        once_date = self.once_date_entry.get_text().strip()
        once_at = f"{once_date} {time_hhmm}" if (mode == "specific_time" and repeat_kind == "once" and once_date) else ""
        model_val = force_model if force_model is not None else self._selected_model()
        effort_val = self._selected_effort()
        if provider in PROVIDERS:
            model_val, effort_val = validate_model_and_effort(provider, model_val, effort_val)
        profile = self._selected_profile()
        resolved_group = (
            quota_group
            if quota_group is not None
            else ((self.quota_group_combo.get_active_id() or "") if provider == "antigravity" else "")
        )
        label_val = label_override if label_override is not None else self.label_entry.get_text().strip()
        orig = self._original_ping
        return PingConfig(
            id=orig.id if orig is not None else "",
            provider=provider,
            label=label_val,
            mode=mode,
            enabled=self.enabled_check.get_active(),
            color=normalize_hex_color(self._selected_color),
            schedule_kind=repeat_kind,
            time_of_day=time_hhmm,
            weekdays=weekdays,
            once_at=once_at,
            active_hours_enabled=self.active_hours_check.get_active(),
            active_start=active_start,
            active_end=active_end,
            delay_seconds=self.delay_spin.get_value_as_int(),
            skip_if_active=self.skip_active_check.get_active(),
            message=self.message_entry.get_text(),
            model=model_val,
            effort=effort_val,
            profile=profile,
            quota_group=resolved_group,
            created_at=orig.created_at if orig is not None else 0.0,
            updated_at=orig.updated_at if orig is not None else 0.0,
            last_ping_at=orig.last_ping_at if orig is not None else None,
            last_status=orig.last_status if orig is not None else "",
            last_detail=orig.last_detail if orig is not None else "",
            next_run_at=orig.next_run_at if orig is not None else None,
            ping_count=orig.ping_count if orig is not None else 0,
            consecutive_errors=orig.consecutive_errors if orig is not None else 0,
        )

    def build_pings(self) -> list[PingConfig]:
        """Build one or two PingConfig objects (for Antigravity 'both' pool mode)."""
        if self._is_antigravity_both():
            base_label = self.label_entry.get_text().strip()
            configs: list[PingConfig] = []
            for group in ANTIGRAVITY_QUOTA_GROUPS:
                label = f"{base_label} ({group})" if base_label else ""
                configs.append(
                    self._build_single_ping(
                        quota_group=group,
                        force_model="",
                        label_override=label,
                    )
                )
            return configs
        return [self._build_single_ping()]

    def build_ping(self) -> PingConfig:
        """Build a PingConfig from current dialog controls (does not validate or save)."""
        return self.build_pings()[0]

    def _set_preview(self, text: str, *, error: bool = False) -> None:
        ctx = self.preview_box.get_style_context()
        if error:
            ctx.add_class("ping-preview-error")
            self.preview_icon.set_from_icon_name("dialog-error-symbolic", Gtk.IconSize.BUTTON)
        else:
            ctx.remove_class("ping-preview-error")
            self.preview_icon.set_from_icon_name("alarm-symbolic", Gtk.IconSize.BUTTON)
        self.preview_label.set_text(text)

    def _validate(self, *_):
        if self.closed:
            return
        try:
            candidates = self.build_pings()
            for candidate in candidates:
                candidate.validate()
            candidate = candidates[0]
            now_ts = time.time()
            if (
                candidate.mode == "specific_time"
                and candidate.schedule_kind == "once"
                and not self.editing
            ):
                next_ts = next_specific_time(candidate, now_ts)
                if next_ts is None:
                    raise ValueError("One-time ping date and time must be in the future.")
            quota = self.quotas.get(candidate.provider)
            if not candidate.enabled:
                if len(candidates) == 2:
                    self._set_preview(
                        "Starts paused — creates 2 separate pings (Gemini + Claude/GPT) ready to toggle On."
                    )
                else:
                    self._set_preview("Starts paused — save now and toggle On whenever you want it active.")
            elif len(candidates) == 2:
                if candidate.mode == "specific_time":
                    next_ts = next_specific_time(candidate, now_ts)
                    if next_ts is None:
                        self._set_preview("One-time ping date has already passed.")
                    else:
                        countdown = format_countdown(next_ts - now_ts)
                        self._set_preview(
                            f"Creates 2 separate pings (Gemini + Claude/GPT) · Next run: {_format_timestamp(next_ts)} (in {countdown})"
                        )
                else:
                    summaries = []
                    for cand in candidates:
                        decision = evaluate_ping(cand, now_ts, quota=quota)
                        if decision.next_run_at is not None and decision.next_run_at > now_ts:
                            summaries.append(
                                f"{cand.quota_group}: in {format_countdown(decision.next_run_at - now_ts)}"
                            )
                        elif decision.due:
                            summaries.append(f"{cand.quota_group}: ready now")
                        else:
                            summaries.append(f"{cand.quota_group}: {decision.reason}")
                    self._set_preview(f"Creates 2 separate pings — {'; '.join(summaries)}")
            elif candidate.mode == "specific_time":
                next_ts = next_specific_time(candidate, now_ts)
                if next_ts is None:
                    self._set_preview("One-time ping date has already passed.")
                else:
                    countdown = format_countdown(next_ts - now_ts)
                    self._set_preview(
                        f"Next ping: {_format_timestamp(next_ts)} (in {countdown})"
                    )
            else:
                decision = evaluate_ping(candidate, now_ts, quota=quota)
                if decision.next_run_at is not None and decision.next_run_at > now_ts:
                    countdown = format_countdown(decision.next_run_at - now_ts)
                    self._set_preview(
                        f"Next ping: {_format_timestamp(decision.next_run_at)} (in {countdown}) · {decision.reason}"
                    )
                elif decision.due:
                    if candidate.provider in QUOTA_TRACKED_PROVIDERS and quota is None:
                        interval_text = "7 days" if candidate.mode == "auto_weekly" else "5 hours"
                        self._set_preview(
                            f"Tracks quota reset (+{candidate.delay_seconds}s delay); falls back to every {interval_text} when quota is unavailable."
                        )
                    else:
                        self._set_preview(f"Ready to ping right away ({decision.reason}).")
                else:
                    self._set_preview(decision.reason)
        except ValueError as exc:
            self._set_preview(str(exc), error=True)
            self.save_button.set_sensitive(False)
            return
        self.save_button.set_sensitive(True)

    def _on_key(self, _widget, event) -> bool:
        if (
            event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)
            and event.state & Gdk.ModifierType.CONTROL_MASK
        ):
            if self.save_button.get_sensitive():
                self.response(Gtk.ResponseType.OK)
            return True
        if event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right) and not (
            event.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SHIFT_MASK)
        ):
            focused = self.get_focus()
            if focused is self.cancel and event.keyval == Gdk.KEY_Right and self.save_button.get_sensitive():
                self.save_button.grab_focus()
                return True
            if focused is self.save_button and event.keyval == Gdk.KEY_Left and self.cancel.get_sensitive():
                self.cancel.grab_focus()
                return True
        return False

    def _response(self, _dialog, response: int) -> None:
        if response != Gtk.ResponseType.OK:
            self.destroy()
            return
        self._validate()
        if not self.save_button.get_sensitive():
            return
        try:
            candidates = self.build_pings()
            for candidate in candidates:
                candidate.validate()
            now_ts = time.time()
            saved_list: list[PingConfig] = []
            for candidate in candidates:
                quota = self.quotas.get(candidate.provider)
                if candidate.enabled:
                    next_run = evaluate_ping(candidate, now_ts, quota=quota).next_run_at
                    candidate = replace(candidate, next_run_at=next_run)
                else:
                    candidate = replace(candidate, next_run_at=None)
                saved_list.append(self.store.save(candidate))
        except Exception as exc:
            self._set_preview(str(exc), error=True)
            return
        self.saved_pings = tuple(saved_list)
        self.saved_ping = saved_list[0]
        _notify_tray_ping_sync()
        if self.on_saved is not None:
            self.on_saved(saved_list[0], not self.editing)
        self.destroy()

    def _destroyed(self, *_):
        self.closed = True
        try:
            Gtk.StyleContext.remove_provider_for_screen(self.get_screen(), self.css_provider)
        except Exception:
            pass


class PingRow(Gtk.ListBoxRow):
    """One compact quota ping row inside the Targets & actions Quota pings group."""

    def __init__(self, ping: PingConfig, section: "PingGroupSection"):
        super().__init__()
        self.set_selectable(False)
        self.set_can_focus(False)
        self.set_activatable(False)
        self.ping = ping
        self.ping_id = ping.id
        self.provider_id = ping.provider
        self.section = section
        self._updating_toggle = False
        self._delete_shift_held = False
        self._running = False
        self._stripe_color = resolve_display_color(ping.effective_color(), dark=_is_dark_widget(self))

        self.get_style_context().add_class("ping-row")
        self.connect_after("draw", self._draw_stripe)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        body.set_margin_start(10)
        body.set_margin_end(6)
        body.set_margin_top(6)
        body.set_margin_bottom(6)

        # Line 1: Title + colored schedule badge pill + state pill
        line1 = Gtk.Box(spacing=6)
        self.title_label = Gtk.Label(xalign=0, hexpand=True)
        self.title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_label.set_width_chars(1)
        self.title_label.set_max_width_chars(32)
        self.title_label.get_style_context().add_class("ping-row-title")

        self.schedule_badge = Gtk.Label()
        self.schedule_badge.set_ellipsize(Pango.EllipsizeMode.END)
        self.schedule_badge.set_max_width_chars(18)
        self.schedule_badge.get_style_context().add_class("ping-schedule-badge")

        self.state_pill = Gtk.Label()
        self.state_pill.get_style_context().add_class("ping-state-pill")

        line1.pack_start(self.title_label, True, True, 0)
        line1.pack_start(self.schedule_badge, False, False, 0)
        line1.pack_start(self.state_pill, False, False, 0)
        body.pack_start(line1, False, False, 0)

        # Line 2: Live status/countdown + right-aligned inline action bar
        # Using a FlowBox lets status and buttons share one line when wide and
        # wrap cleanly without clipping at narrow widths (>=250px).
        self.line2 = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1,
            max_children_per_line=2,
            column_spacing=6,
            row_spacing=3,
            homogeneous=False,
        )
        self.line2.get_style_context().add_class("ping-row-line2")

        self.status_label = Gtk.Label(xalign=0, hexpand=True)
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.status_label.set_width_chars(1)
        self.status_label.get_style_context().add_class("ping-row-status")

        self.action_bar = Gtk.Box(spacing=4, halign=Gtk.Align.END)

        # Linked segmented On | Pause buttons
        self.toggle_group = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.toggle_group.get_style_context().add_class("linked")
        self.toggle_group.get_style_context().add_class("ping-toggle-group")

        self.on_button = Gtk.ToggleButton()
        on_box = Gtk.Box(spacing=3)
        on_box.pack_start(Gtk.Image.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.MENU), False, False, 0)
        on_box.pack_start(Gtk.Label(label="On"), False, False, 0)
        self.on_button.add(on_box)
        self.on_button.get_style_context().add_class("ping-on-btn")
        self.on_button.set_tooltip_text("Enable this quota ping (Space)")
        self.on_button.get_accessible().set_name("Turn ping On")
        self.on_button.connect("toggled", self._on_toggled, True)

        self.pause_button = Gtk.ToggleButton()
        pause_box = Gtk.Box(spacing=3)
        pause_box.pack_start(Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.MENU), False, False, 0)
        pause_box.pack_start(Gtk.Label(label="Pause"), False, False, 0)
        self.pause_button.add(pause_box)
        self.pause_button.get_style_context().add_class("ping-pause-btn")
        self.pause_button.set_tooltip_text("Pause this quota ping without deleting it (Space)")
        self.pause_button.get_accessible().set_name("Pause ping")
        self.pause_button.connect("toggled", self._on_toggled, False)

        self.toggle_group.pack_start(self.on_button, False, False, 0)
        self.toggle_group.pack_start(self.pause_button, False, False, 0)
        self.action_bar.pack_start(self.toggle_group, False, False, 0)

        self.ping_now_button = Gtk.Button.new_from_icon_name("mail-send-symbolic", Gtk.IconSize.MENU)
        self.ping_now_button.get_style_context().add_class("ping-action-btn")
        self.ping_now_button.set_tooltip_text("Send this ping now")
        self.ping_now_button.get_accessible().set_name("Ping now")
        self.ping_now_button.connect("clicked", lambda *_: self.section.ping_now(self.ping_id))
        self.action_bar.pack_start(self.ping_now_button, False, False, 0)

        self.edit_button = Gtk.Button.new_from_icon_name("document-edit-symbolic", Gtk.IconSize.MENU)
        self.edit_button.get_style_context().add_class("ping-action-btn")
        self.edit_button.set_tooltip_text("Edit this quota ping (Enter)")
        self.edit_button.get_accessible().set_name("Edit ping")
        self.edit_button.connect("clicked", lambda *_: self.section.edit_ping(self.ping_id))
        self.action_bar.pack_start(self.edit_button, False, False, 0)

        self.delete_button = Gtk.Button.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.MENU)
        self.delete_button.get_style_context().add_class("ping-action-btn")
        self.delete_button.get_style_context().add_class("ping-delete-btn")
        self.delete_button.set_tooltip_text("Delete this quota ping (Shift+Click skips confirmation)")
        self.delete_button.get_accessible().set_name("Delete ping")
        self.delete_button.connect("button-press-event", self._record_delete_modifier)
        self.delete_button.connect("clicked", self._delete_clicked)
        self.action_bar.pack_start(self.delete_button, False, False, 0)

        self.line2.add(self.status_label)
        self.line2.add(self.action_bar)
        for child in self.line2.get_children():
            child.set_can_focus(False)
        body.pack_start(self.line2, False, False, 0)

        self.add(body)
        self.update_ping(ping, running=False)
        self.show_all()

    def _record_delete_modifier(self, _widget, event) -> bool:
        self._delete_shift_held = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        return False

    def _delete_clicked(self, *_):
        ok, state = Gtk.get_current_event_state()
        shift = self._delete_shift_held or (ok and bool(state & Gdk.ModifierType.SHIFT_MASK))
        self._delete_shift_held = False
        self.section.delete_ping(self.ping_id, confirm=not shift)

    def _on_toggled(self, btn: Gtk.ToggleButton, enable_value: bool) -> None:
        if self._updating_toggle:
            return
        if not btn.get_active():
            if self.ping.enabled == enable_value:
                self._updating_toggle = True
                try:
                    btn.set_active(True)
                finally:
                    self._updating_toggle = False
            return
        if self.ping.enabled != enable_value:
            self.section.set_ping_enabled(self.ping_id, enable_value)

    def _draw_stripe(self, widget: Gtk.Widget, cr) -> bool:
        _draw_ping_stripe(cr, widget.get_allocated_height(), self._stripe_color, inset=3)
        return False

    def _apply_badge_and_row_classes(self, dark: bool) -> None:
        ctx = self.get_style_context()
        for cls in list(ctx.list_classes()):
            if cls.startswith("ping-color-"):
                ctx.remove_class(cls)
        badge_ctx = self.schedule_badge.get_style_context()
        for cls in list(badge_ctx.list_classes()):
            if cls.startswith("ping-color-"):
                badge_ctx.remove_class(cls)
        color_cls = _color_css_class(self.ping.effective_color())
        ctx.add_class(color_cls)
        badge_ctx.add_class(color_cls)
        if self.ping.enabled:
            ctx.remove_class("ping-row-paused")
            self._stripe_color = resolve_display_color(self.ping.effective_color(), dark=dark)
        else:
            ctx.add_class("ping-row-paused")
            self._stripe_color = "#80868b" if dark else "#757575"

    def update_ping(self, ping: PingConfig, *, running: bool = False, quota=None, now_ts: float | None = None) -> None:
        self.ping = ping
        self.provider_id = ping.provider
        self._running = running or ping.last_status == "running"
        dark = _is_dark_widget(self)
        self._apply_badge_and_row_classes(dark)

        title = _ping_row_title(ping)
        self.title_label.set_markup(f"<b>{GLib.markup_escape_text(title)}</b>")
        self.schedule_badge.set_text(ping.schedule_badge())

        self._updating_toggle = True
        try:
            self.on_button.set_active(ping.enabled)
            self.pause_button.set_active(not ping.enabled)
        finally:
            self._updating_toggle = False

        self.ping_now_button.set_sensitive(not self._running)
        self.update_countdown(
            time.time() if now_ts is None else now_ts,
            quota=quota,
            running=self._running,
        )
        self._update_tooltip()
        self.queue_draw()

    def update_countdown(self, now_ts: float, *, quota=None, running: bool | None = None) -> None:
        if running is not None:
            self._running = running
        ping = self.ping
        pill_ctx = self.state_pill.get_style_context()
        for old in ("ping-state-on", "ping-state-paused", "ping-state-running"):
            pill_ctx.remove_class(old)
        if self._running:
            self.state_pill.set_text("↻ Pinging…")
            pill_ctx.add_class("ping-state-running")
            self.status_label.set_text("Sending ping now…")
            self.ping_now_button.set_sensitive(False)
            return

        self.ping_now_button.set_sensitive(True)
        if not ping.enabled:
            self.state_pill.set_text("⏸ Paused")
            pill_ctx.add_class("ping-state-paused")
            if ping.last_ping_at is not None:
                self.status_label.set_text(f"Paused · last {_format_timestamp_short(ping.last_ping_at)}")
            else:
                self.status_label.set_text("Paused")
            return

        self.state_pill.set_text("● On")
        pill_ctx.add_class("ping-state-on")

        # Pure in-memory countdown calculation — zero disk writes.
        next_ts = ping.next_run_at
        reason = ""
        if next_ts is None or (ping.mode == "auto_5h" or ping.mode == "auto_weekly") and quota is not None:
            decision = evaluate_ping(ping, now_ts, quota=quota)
            next_ts = decision.next_run_at
            reason = decision.reason
        elif next_ts <= now_ts:
            decision = evaluate_ping(ping, now_ts, quota=quota)
            next_ts = decision.next_run_at
            reason = decision.reason

        if ping.last_status == "error" and ping.consecutive_errors > 0:
            if next_ts is not None and next_ts > now_ts:
                self.status_label.set_text(
                    f"Retry in {format_countdown(next_ts - now_ts)} · last error"
                )
            else:
                detail = ping.last_detail.strip().splitlines()[0] if ping.last_detail.strip() else "Ping failed"
                self.status_label.set_text(f"Error: {detail[:40]}")
            return

        if next_ts is not None and next_ts > now_ts:
            countdown = format_countdown(next_ts - now_ts)
            when_short = _format_timestamp_short(next_ts)
            self.status_label.set_text(f"Next in {countdown} ({when_short})")
        elif ping.mode == "specific_time" and ping.schedule_kind == "once" and ping.last_ping_at:
            self.status_label.set_text("Completed")
        elif reason:
            self.status_label.set_text(reason)
        elif ping.mode in ("auto_weekly", "auto_5h"):
            self.status_label.set_text("Watching quota reset")
        else:
            self.status_label.set_text("Scheduled")

    def _update_tooltip(self) -> None:
        ping = self.ping
        lines = [
            _ping_row_title(ping),
            f"Provider: {PROVIDER_LABELS.get(ping.provider, ping.provider)}",
            f"Mode: {PING_MODE_LABELS.get(ping.mode, ping.mode)}",
            f"Schedule: {_schedule_description(ping)}",
            f"State: {'Pinging…' if self._running else ('On' if ping.enabled else 'Paused')}",
            f"Last ping: {_format_timestamp(ping.last_ping_at)}"
            + (f" ({ping.last_status})" if ping.last_status else ""),
        ]
        if ping.last_detail:
            lines.append(f"Detail: {ping.last_detail}")
        lines.append(f"Total pings: {ping.ping_count}")
        if ping.consecutive_errors:
            lines.append(f"Consecutive errors: {ping.consecutive_errors}")
        if ping.quota_group:
            lines.append(f"Quota pool: {ping.quota_group}")
        if ping.model:
            lines.append(f"Model: {ping.model}")
        elif ping.provider in STATIC_CHEAPEST_PING_MODELS:
            lines.append(f"Model: Auto cheapest ({STATIC_CHEAPEST_PING_MODELS[ping.provider]})")
        elif ping.provider in ("codex", "antigravity", "muse"):
            lines.append("Model: Auto cheapest")
        if ping.effort:
            lines.append(f"Effort: {ping.effort}")
        if ping.profile:
            lines.append(f"Profile: {ping.profile}")
        lines.append("Double-click the row to edit")
        tip = "\n".join(lines)
        self.set_tooltip_text(tip)
        self.status_label.set_tooltip_text(tip)


class PingGroupSection(Gtk.Box):
    """Compact Quota pings section embedded under Targets & actions chat list."""

    def __init__(
        self,
        *,
        store: PingStore | None = None,
        get_provider_filter=lambda: "all",
        get_quota=lambda _provider: None,
        on_new=None,
        on_edit=None,
        on_changed=None,
        on_message=None,
        on_quota_refresh=None,
    ):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.store = store if store is not None else PingStore()
        self.get_provider_filter = get_provider_filter
        self.get_quota = get_quota
        self.on_new = on_new
        self.on_edit = on_edit
        self.on_changed = on_changed
        self.on_message = on_message
        self.on_quota_refresh = on_quota_refresh

        self.rows: dict[str, PingRow] = {}
        self._pings: list[PingConfig] = []
        self._pings_by_id: dict[str, PingConfig] = {}
        self._signature = None
        self._local_running_ids: set[str] = set()
        self._prev_running_ids: set[str] = set()
        self._closed = False
        self._css_key = None
        self.expanded = True

        self.css_provider = Gtk.CssProvider()
        self.get_style_context().add_provider_for_screen(
            self.get_screen(),
            self.css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
        )
        self.connect("style-updated", self._rebuild_css)
        self.connect("destroy", self._on_destroy)

        self.set_no_show_all(True)

        self.top_sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        self.pack_start(self.top_sep, False, False, 0)

        self.header_bar = Gtk.Box(spacing=6)
        self.header_bar.get_style_context().add_class("ping-group-header")
        alarm_icon = Gtk.Image.new_from_icon_name("alarm-symbolic", Gtk.IconSize.MENU)
        self.header_title = Gtk.Label(xalign=0)
        self.header_title.set_markup("<b>Quota pings</b>")
        self.count_label = Gtk.Label(xalign=0)
        self.count_label.get_style_context().add_class("dim-label")
        self.count_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.header_disclosure = Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU)
        header_content = Gtk.Box(spacing=6)
        for child in (self.header_disclosure, alarm_icon, self.header_title):
            header_content.pack_start(child, False, False, 0)
        header_content.pack_start(self.count_label, True, True, 0)
        self.header_toggle_button = Gtk.Button()
        self.header_toggle_button.set_relief(Gtk.ReliefStyle.NONE)
        self.header_toggle_button.get_style_context().add_class("ping-group-toggle")
        self.header_toggle_button.add(header_content)
        self.header_toggle_button.connect("clicked", lambda *_: self.set_expanded(not self.expanded))

        self.bulk_toggle_button = Gtk.Button(label="Pause all")
        self.bulk_toggle_button.get_style_context().add_class("ping-header-btn")
        self.bulk_toggle_button.set_no_show_all(True)
        self.bulk_toggle_button.set_tooltip_text("Pause or resume all visible quota pings")
        self.bulk_toggle_button.connect("clicked", lambda *_: self.bulk_toggle_visible())

        self.add_button = Gtk.Button.new_from_icon_name("list-add-symbolic", Gtk.IconSize.MENU)
        self.add_button.get_style_context().add_class("ping-header-btn")
        self.add_button.set_tooltip_text("New quota ping (Ctrl+P)")
        self.add_button.get_accessible().set_name("New quota ping")
        self.add_button.connect("clicked", lambda *_: self.on_new() if self.on_new else None)

        self.header_bar.pack_start(self.header_toggle_button, True, True, 0)
        self.header_bar.pack_end(self.add_button, False, False, 0)
        self.header_bar.pack_end(self.bulk_toggle_button, False, False, 0)
        self.header_bar.show_all()
        self.top_sep.show()
        self.pack_start(self.header_bar, False, False, 0)

        self.ping_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.ping_list.get_style_context().add_class("ping-list")
        self.ping_list.set_activate_on_single_click(False)
        self.ping_list.connect("button-press-event", self._ping_list_button_press)
        self.ping_list.set_filter_func(
            lambda row: self.get_provider_filter() in ("all", row.provider_id)
        )
        self.ping_list.show()
        self.list_revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                         transition_duration=150)
        self.list_revealer.add(self.ping_list)
        self.list_revealer.show()
        self.pack_start(self.list_revealer, False, False, 0)
        self.set_expanded(True)

        self._rebuild_css()

    def set_expanded(self, expanded: bool) -> None:
        """Change only the presentation; scheduling and row data keep running."""
        self.expanded = bool(expanded)
        if not self.expanded:
            toplevel = self.get_toplevel()
            focus = toplevel.get_focus() if isinstance(toplevel, Gtk.Window) else None
            if focus is not None and focus.is_ancestor(self.list_revealer):
                self.header_toggle_button.grab_focus()
        self.list_revealer.set_reveal_child(self.expanded)
        action = "Collapse" if self.expanded else "Expand"
        self.header_disclosure.set_from_icon_name("pan-down-symbolic" if self.expanded else "pan-end-symbolic", Gtk.IconSize.MENU)
        self.header_toggle_button.set_tooltip_text(f"{action} quota pings (Enter / Space)")
        self.header_toggle_button.get_accessible().set_name(f"{action} quota pings")

    def _on_destroy(self, *_):
        self._closed = True
        try:
            Gtk.StyleContext.remove_provider_for_screen(self.get_screen(), self.css_provider)
        except Exception:
            pass

    def _rebuild_css(self, *_):
        if self._closed:
            return
        dark = _is_dark_widget(self)
        colors = tuple(sorted({p.effective_color() for p in self._pings}))
        key = (dark, colors)
        if key == self._css_key:
            return
        self._css_key = key

        header_bg = "rgba(255, 255, 255, 0.07)" if dark else "rgba(0, 0, 0, 0.045)"
        border_col = "rgba(255, 255, 255, 0.16)" if dark else "rgba(0, 0, 0, 0.14)"
        paused_bg = "rgba(255, 255, 255, 0.03)" if dark else "rgba(0, 0, 0, 0.035)"
        on_bg, on_fg = ("#73d99b", "#0f2416") if dark else ("#137333", "#ffffff")
        pause_bg, pause_fg = ("#ffd166", "#2b1d00") if dark else ("#8a5300", "#ffffff")
        run_bg, run_fg = ("#64b5f6", "#0d1f33") if dark else ("#0b57d0", "#ffffff")
        on_hover = "#a5edbf" if dark else "#0d5926"
        pause_hover = "#ffe29a" if dark else "#694000"
        delete_hover, delete_fg = ("#ff8a80", "#38110b") if dark else ("#b3261e", "#ffffff")
        tint_alpha = 0.13 if dark else 0.075

        rules = [
            f".ping-group-header {{ background-color: {header_bg}; border-bottom: 1px solid {border_col}; padding: 5px 8px; }}",
            "button.ping-header-btn { padding: 1px 6px; min-height: 22px; min-width: 22px; font-size: .88em; }",
            "button.ping-group-toggle { padding: 1px 2px; min-height: 22px; }",
            f".ping-row {{ border-bottom: 1px solid {border_col}; }}",
            f".ping-row.ping-row-paused {{ background-color: {paused_bg}; }}",
            ".ping-row.ping-row-paused .ping-row-title { opacity: 0.78; }",
            ".ping-row:selected { background-color: @theme_selected_bg_color; color: @theme_selected_fg_color; }",
            ".ping-row:selected label:not(.ping-schedule-badge):not(.ping-state-pill) { color: @theme_selected_fg_color; opacity: 1; }",
            "label.ping-schedule-badge { border-radius: 3px; padding: 1px 5px; font-size: .82em; font-weight: bold; }",
            "label.ping-state-pill { border-radius: 3px; padding: 1px 5px; font-size: .82em; font-weight: bold; }",
            f"label.ping-state-on, .ping-row:selected label.ping-state-on {{ background-color: {on_bg}; color: {on_fg}; }}",
            f"label.ping-state-paused, .ping-row:selected label.ping-state-paused {{ background-color: {pause_bg}; color: {pause_fg}; }}",
            f"label.ping-state-running, .ping-row:selected label.ping-state-running {{ background-color: {run_bg}; color: {run_fg}; }}",
            ".ping-row-status { font-size: .90em; }",
            ".ping-row-line2 flowboxchild { padding: 0; }",
            ".ping-toggle-group button { padding: 2px 5px; min-height: 22px; font-size: .85em; background-image: none; }",
            f".ping-toggle-group button.ping-on-btn:checked {{ background-image: none; background-color: {on_bg}; color: {on_fg}; border-color: {on_bg}; font-weight: bold; }}",
            f".ping-toggle-group button.ping-on-btn:checked label, .ping-toggle-group button.ping-on-btn:checked image {{ color: {on_fg}; opacity: 1; }}",
            f".ping-toggle-group button.ping-pause-btn:checked {{ background-image: none; background-color: {pause_bg}; color: {pause_fg}; border-color: {pause_bg}; font-weight: bold; }}",
            f".ping-toggle-group button.ping-pause-btn:checked label, .ping-toggle-group button.ping-pause-btn:checked image {{ color: {pause_fg}; opacity: 1; }}",
            f".ping-toggle-group button.ping-on-btn:hover:not(:disabled) {{ background-image: none; background-color: {on_hover}; color: {on_fg}; border-color: {on_hover}; }}",
            f".ping-toggle-group button.ping-pause-btn:hover:not(:disabled) {{ background-image: none; background-color: {pause_hover}; color: {pause_fg}; border-color: {pause_hover}; }}",
            "button.ping-action-btn { padding: 2px 4px; min-height: 22px; min-width: 22px; }",
            f"button.ping-delete-btn:hover:not(:disabled) {{ background-image: none; background-color: {delete_hover}; color: {delete_fg}; border-color: {delete_hover}; }}",
            f"button.ping-delete-btn:hover:not(:disabled) image {{ color: {delete_fg}; }}",
        ]
        for color_hex in colors:
            cls = _color_css_class(color_hex)
            disp = resolve_display_color(color_hex, dark=dark)
            fg = contrast_foreground(disp)
            r, g, b = _hex_to_rgb_floats(disp)
            rules.append(
                f".ping-row.{cls}:not(.ping-row-paused):not(:selected) {{ background-color: rgba({round(r*255)}, {round(g*255)}, {round(b*255)}, {tint_alpha}); }}"
            )
            rules.append(
                f"label.ping-schedule-badge.{cls}, .ping-row:selected label.ping-schedule-badge.{cls} {{ background-color: {disp}; color: {fg}; }}"
            )
        self.css_provider.load_from_data("\n".join(rules).encode("utf-8"))
        for row in self.rows.values():
            row._apply_badge_and_row_classes(dark)
            row.queue_draw()

    def all_pings(self) -> list[PingConfig]:
        return list(self._pings)

    def visible_pings(self) -> list[PingConfig]:
        provider = self.get_provider_filter()
        return [p for p in self._pings if provider in ("all", p.provider)]

    def has_visible_pings(self) -> bool:
        return bool(self.visible_pings())

    def _safe_load_pings(self) -> list[PingConfig]:
        try:
            return self.store.list_pings()
        except Exception as exc:
            if self.on_message is not None:
                self.on_message(f"Cannot read quota pings: {exc}", "warning")
            return []

    def refresh(self, *, only_changed: bool = False) -> bool:
        """Reload pings from SQLite and update rows. Returns True if a running ping just finished."""
        pings = self._safe_load_pings()
        running_ids = set(self._local_running_ids) | {p.id for p in pings if p.last_status == "running"}
        finished_ids = self._prev_running_ids - running_ids
        self._prev_running_ids = running_ids

        provider_filter = self.get_provider_filter()
        sig = (
            tuple(
                (
                    p.id, p.provider, p.label, p.mode, p.enabled, p.color,
                    p.schedule_kind, p.time_of_day, p.weekdays, p.once_at,
                    p.active_hours_enabled, p.active_start, p.active_end,
                    p.delay_seconds, p.skip_if_active, p.message, p.model,
                    p.effort, p.profile, p.quota_group, p.last_ping_at,
                    p.last_status, p.last_detail, p.next_run_at, p.ping_count,
                    p.consecutive_errors,
                )
                for p in pings
            ),
            tuple(sorted(running_ids)),
            provider_filter,
        )
        if only_changed and sig == self._signature:
            return bool(finished_ids)

        self._signature = sig
        self._pings = pings
        self._pings_by_id = {p.id: p for p in pings}
        self._rebuild_css()

        current_ids = {p.id for p in pings}
        for pid in list(self.rows):
            if pid not in current_ids:
                self.ping_list.remove(self.rows.pop(pid))

        now_ts = time.time()
        for ping in pings:
            quota = self.get_quota(ping.provider)
            row = self.rows.get(ping.id)
            if row is None:
                row = PingRow(ping, self)
                self.ping_list.add(row)
                self.rows[ping.id] = row
            else:
                row.update_ping(
                    ping,
                    running=ping.id in running_ids,
                    quota=quota,
                    now_ts=now_ts,
                )

        self.ping_list.invalidate_filter()
        self._sync_header_and_visibility()
        if finished_ids and self.on_quota_refresh is not None:
            self.on_quota_refresh()
        return bool(finished_ids)

    def apply_filter(self) -> None:
        self.ping_list.invalidate_filter()
        self._sync_header_and_visibility()

    def _ping_list_button_press(self, _widget, event) -> bool:
        if event.button != 1 or event.type != Gdk.EventType.DOUBLE_BUTTON_PRESS:
            return False
        window = self.get_toplevel()
        origin = window.get_window().get_origin()
        list_position = self.ping_list.translate_coordinates(window, 0, 0)
        if list_position is None:
            return False
        list_y = origin[-1] + list_position[1]
        row = self.ping_list.get_row_at_y(int(event.y_root - list_y))
        if row is None:
            return False
        for button in (row.on_button, row.pause_button, row.ping_now_button, row.edit_button, row.delete_button):
            point = button.translate_coordinates(window, 0, 0)
            if point is not None:
                x, y = origin[-2] + point[0], origin[-1] + point[1]
                if x <= event.x_root < x + button.get_allocated_width() and y <= event.y_root < y + button.get_allocated_height():
                    return False
        self.edit_ping(row.ping_id)
        return True

    def _sync_header_and_visibility(self) -> None:
        visible = self.visible_pings()
        self.set_visible(bool(visible))
        if not visible:
            return
        on_count = sum(1 for p in visible if p.enabled)
        paused_count = len(visible) - on_count
        parts = []
        if on_count:
            parts.append(f"{on_count} on")
        if paused_count:
            parts.append(f"{paused_count} paused")
        self.count_label.set_text(" · ".join(parts))

        if len(visible) >= 2:
            if on_count > 0:
                self.bulk_toggle_button.set_label("Pause all")
                self.bulk_toggle_button.set_tooltip_text("Pause all visible quota pings")
            else:
                self.bulk_toggle_button.set_label("Resume all")
                self.bulk_toggle_button.set_tooltip_text("Resume all visible quota pings")
            self.bulk_toggle_button.set_visible(True)
        else:
            self.bulk_toggle_button.set_visible(False)

    def update_countdowns(self, now_ts: float | None = None) -> None:
        """Refresh countdown labels in memory only (no disk reads or writes)."""
        if self._closed or not self.rows:
            return
        ts = time.time() if now_ts is None else now_ts
        for row in self.rows.values():
            running = row.ping_id in self._local_running_ids or row.ping.last_status == "running"
            row.update_countdown(ts, quota=self.get_quota(row.provider_id), running=running)

    def _after_mutation(self, *, notify_tray: bool = True) -> None:
        self.refresh()
        if notify_tray:
            _notify_tray_ping_sync()
        if self.on_changed is not None:
            self.on_changed()

    def set_ping_enabled(self, ping_id: str, enabled: bool) -> None:
        updated = self.store.set_enabled(ping_id, enabled)
        if updated is None:
            return
        self._after_mutation()
        if self.on_message is not None:
            state_word = "enabled" if enabled else "paused"
            self.on_message(f"Quota ping {state_word}: {updated.display_name()}", "normal", provider=updated.provider)

    def toggle_ping(self, ping_id: str) -> None:
        ping = self._pings_by_id.get(ping_id) or self.store.get(ping_id)
        if ping is None:
            return
        self.set_ping_enabled(ping_id, not ping.enabled)

    def bulk_toggle_visible(self) -> None:
        visible = self.visible_pings()
        if not visible:
            return
        any_on = any(p.enabled for p in visible)
        new_enabled = not any_on
        provider = self.get_provider_filter()
        self.store.set_all_enabled(new_enabled, provider=None if provider == "all" else provider)
        self._after_mutation()
        if self.on_message is not None:
            action = "Paused" if not new_enabled else "Resumed"
            self.on_message(f"{action} {len(visible)} visible quota ping(s).", "normal")

    def edit_ping(self, ping_id: str) -> None:
        ping = self._pings_by_id.get(ping_id) or self.store.get(ping_id)
        if ping is not None and self.on_edit is not None:
            self.on_edit(ping)

    def delete_ping(self, ping_id: str, *, confirm: bool = True) -> bool:
        ping = self._pings_by_id.get(ping_id) or self.store.get(ping_id)
        if ping is None:
            return False
        if confirm:
            dialog = ConfirmDeleteDialog(self, ping)
            try:
                response = dialog.run()
            finally:
                dialog.destroy()
            if response != Gtk.ResponseType.OK:
                return False
        deleted = self.store.delete(ping_id)
        if deleted:
            self._after_mutation()
            if self.on_message is not None:
                self.on_message(f"Deleted quota ping: {ping.display_name()}", "normal", provider=ping.provider)
        return deleted

    def ping_now(self, ping_id: str) -> None:
        ping = self._pings_by_id.get(ping_id) or self.store.get(ping_id)
        if ping is None or ping_id in self._local_running_ids:
            return
        self._local_running_ids.add(ping_id)
        self.refresh()
        if self.on_message is not None:
            self.on_message(f"Sending quota ping: {ping.display_name()}…", "normal", provider=ping.provider)

        def _worker():
            try:
                response = tray_control.request("ping_now", timeout=3, ping_id=ping_id)
            except Exception as exc:
                if not _is_tray_unavailable_error(exc):
                    GLib.idle_add(self._finish_ping_now, ping, False, str(exc), False)
                    return
                # Fallback: execute directly in background thread when tray is unreachable.
                self._run_local_ping(ping)
                return

            if isinstance(response, dict) and response.get("ok") is False:
                detail = str(response.get("error") or "Ping failed")
                GLib.idle_add(self._finish_ping_now, ping, False, detail, False)
                return
            if isinstance(response, dict) and response.get("started"):
                GLib.idle_add(self._finish_tray_ping_started, ping)
                return
            # Tray returned a generic status dict (older tray or stub without ping_now) — run locally.
            self._run_local_ping(ping)

        threading.Thread(target=_worker, name=f"ping-now-{ping_id[:8]}", daemon=True).start()

    def _run_local_ping(self, ping: PingConfig) -> None:
        self.store.mark_running(ping.id, now=time.time())
        try:
            result = ping_delivery.send_ping(ping, source="manual")
        except Exception as exc:
            result = ping_delivery.PingResult(ok=False, status="error", detail=str(exc) or "Ping failed")
        done_ts = time.time()
        latest = self.store.get(ping.id)
        if latest is not None:
            next_run_at = _compute_post_ping_next_run(latest, result, done_ts)
            self.store.record_result(
                ping.id,
                status=result.status,
                detail=result.detail,
                pinged_at=done_ts,
                next_run_at=next_run_at,
                increment_count=result.ok,
                reset_errors=result.ok,
                increment_errors=(not result.ok and result.status == "error"),
                disable=False,
            )
        GLib.idle_add(self._finish_ping_now, ping, result.ok, result.detail, True)

    def _finish_tray_ping_started(self, ping: PingConfig) -> bool:
        if self._closed:
            return False
        self._local_running_ids.discard(ping.id)
        self.refresh()
        return False

    def _finish_ping_now(self, ping: PingConfig, ok: bool, detail: str, refresh_quota: bool) -> bool:
        if self._closed:
            return False
        self._local_running_ids.discard(ping.id)
        self.refresh()
        if self.on_message is not None:
            prefix = "Quota ping sent" if ok else "Quota ping failed"
            self.on_message(
                f"{prefix} ({ping.display_name()}): {detail}",
                "success" if ok else "error",
                provider=ping.provider,
            )
        if refresh_quota and self.on_quota_refresh is not None:
            self.on_quota_refresh()
        return False
