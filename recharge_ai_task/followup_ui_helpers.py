"""Pure formatting, state helpers, and GTK builders for follow-up queue UI."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .domain.errors import UnsupportedCapability
from .followup_queue import STOP_TRACKING_STATUSES
from .provider_registry import provider_capabilities


@dataclass(frozen=True)
class CancellationStatusInfo:
    """Explicit cancellation semantics for one follow-up queue item."""

    code: str
    badge_text: str
    tone: str
    action_label: str
    tooltip: str
    remote_cancel_supported: bool

_FOLLOWUP_STATUS_LABELS = {
    "queued": ("Queued", None),
    "dispatching": ("Sending…", "warning"),
    "native_queued": ("In Codex", "success"),
    "sent": ("Sent ✓", "success"),
    "failed": ("Failed ⚠", "error"),
    "uncertain": ("Unconfirmed ⚠", "error"),
}

_ACTIVE_FOLLOWUP_STATUSES = frozenset({"queued", "dispatching", "native_queued"})
_ISSUE_FOLLOWUP_STATUSES = frozenset({"failed", "uncertain"})

_STOP_TRACKING_DIALOG_CLS = None


def escape_markup(text: object) -> str:
    """Escape text for Pango markup identically to ``GLib.markup_escape_text``."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def truncate_preview(text: str, max_len: int = 120) -> str:
    """Collapse newlines into spaces and truncate with an ellipsis if needed."""
    preview = " ".join(str(text).splitlines()).strip()
    if max_len > 1 and len(preview) > max_len:
        return preview[: max_len - 1] + "…"
    return preview


def new_chat_model_summary(target) -> str:
    """Format model and effort summary text for a queued ``new_chat`` target."""
    if target is None or target.kind != "new_chat":
        return ""
    data = target.new_chat or {}
    model = str(data.get("model") or "").strip()
    effort = str(data.get("effort") or "").strip()
    parts = []
    if model:
        parts.append(f"Model: {model}")
    if effort:
        parts.append(f"Effort: {effort}")
    return " · ".join(parts)


def followup_kind_label(kind: str) -> str:
    return "Goal" if kind == "goal" else "Message"


def followup_trigger_label(trigger: str) -> str:
    return "After goal" if trigger == "after_goal" else "After turn"


def followup_mode_label(delivery_mode: str) -> str:
    return "Native Codex" if delivery_mode == "native" else "Auto-watch"


def followup_status_meta(status: str, colors: dict[str, str]) -> tuple[str, str | None]:
    """Return ``(label, color_or_none)`` for a follow-up item status."""
    label, color_key = _FOLLOWUP_STATUS_LABELS.get(status, (status, None))
    return label, (colors[color_key] if color_key and color_key in colors else None)


def followup_status_badge(status: str, colors: dict[str, str]) -> str:
    """Render a follow-up status badge as Pango markup."""
    text, color = followup_status_meta(status, colors)
    escaped = escape_markup(text)
    return f"<span foreground='{color}' weight='bold'>{escaped}</span>" if color else f"<b>{escaped}</b>"


def followup_outcome_level(status: str) -> str:
    """Map a follow-up dispatch outcome status to a UI message level."""
    if status in {"failed", "uncertain"}:
        return "error"
    if status in {"skipped", "fallback"}:
        return "warning"
    return "success"


def followup_feedback_markup(text: str, level: str, colors: dict[str, str]) -> tuple[str, bool]:
    """Return ``(text_or_markup, is_markup)`` for composer feedback labels."""
    if not text:
        return "", False
    if level in colors:
        return f"<span foreground='{colors[level]}'>{escape_markup(text)}</span>", True
    return text, False


def followup_cancellation_info(
    item,
    *,
    native_queue_cancellation: bool | None = None,
) -> CancellationStatusInfo:
    """Classify real cancellation capability vs local stop-tracking for ``item``."""
    status = item.status
    if status == "queued":
        return CancellationStatusInfo(
            code="local_cancel",
            badge_text="Cancellable locally",
            tone="neutral",
            action_label="Cancel",
            tooltip=(
                "Not sent to the provider yet. Removing this item cancels it locally before dispatch."
            ),
            remote_cancel_supported=False,
        )
    if status == "dispatching":
        return CancellationStatusInfo(
            code="in_flight_locked",
            badge_text="In flight (locked)",
            tone="info",
            action_label="Delete",
            tooltip=(
                "Delivery is currently in flight; cancellation and removal are locked until dispatch finishes."
            ),
            remote_cancel_supported=False,
        )
    if status == "native_queued":
        can_cancel = native_queue_cancellation
        if can_cancel is None:
            try:
                can_cancel = bool(provider_capabilities(item.provider).native_queue_cancellation)
            except UnsupportedCapability:
                can_cancel = False
        if can_cancel:
            return CancellationStatusInfo(
                code="native_cancellable",
                badge_text="In provider queue (cancellable)",
                tone="info",
                action_label="Cancel",
                tooltip=(
                    "Already submitted to the provider queue. Cancelling requests native remote cancellation."
                ),
                remote_cancel_supported=True,
            )
        return CancellationStatusInfo(
            code="native_unverified_cancel",
            badge_text="In provider queue (cannot cancel remotely)",
            tone="warning",
            action_label="Stop tracking",
            tooltip=(
                "This provider does not support remote queue cancellation. "
                "Stopping tracking only removes Recharge's local record; the message may still run in the provider."
            ),
            remote_cancel_supported=False,
        )
    if status == "uncertain":
        return CancellationStatusInfo(
            code="uncertain_stop_tracking",
            badge_text="Uncertain (stop tracking only)",
            tone="error",
            action_label="Stop tracking",
            tooltip=(
                "Recharge cannot confirm or cancel whether this item was delivered. "
                "Stopping tracking only removes Recharge's local record and does not cancel remote execution; inspect the chat before re-sending."
            ),
            remote_cancel_supported=False,
        )
    return CancellationStatusInfo(
        code="local_history",
        badge_text="Local history",
        tone="muted",
        action_label="Delete",
        tooltip="Removing this item deletes only local history; it does not affect past provider execution.",
        remote_cancel_supported=False,
    )


def followup_cancellation_header_note(items: Sequence[Any], colors: dict[str, str]) -> str:
    """Summarize non-cancellable native or uncertain items for the queue strip header."""
    parts = []
    non_cancel_native = 0
    uncertain_count = 0
    for item in items:
        info = followup_cancellation_info(item)
        if info.code == "native_unverified_cancel":
            non_cancel_native += 1
        elif info.code == "uncertain_stop_tracking":
            uncertain_count += 1
    if non_cancel_native:
        parts.append(
            f"<span foreground='{colors['warning']}' weight='bold'>"
            f"{non_cancel_native} cannot cancel remotely</span>"
        )
    if uncertain_count:
        parts.append(
            f"<span foreground='{colors['error']}' weight='bold'>"
            f"{uncertain_count} unconfirmed</span>"
        )
    return (" · " + " · ".join(parts)) if parts else ""


def followup_strip_mode_text(active_items: Sequence[Any]) -> str:
    """Describe the delivery mode mix across active follow-up items."""
    modes = {item.delivery_mode for item in active_items}
    if modes == {"native", "watched"}:
        return "Hybrid (Codex + Watch)"
    if modes == {"native"}:
        return "Native Codex"
    return "Auto-watch"


def followup_tab_summary(
    items: Sequence[Any],
    *,
    supported: bool,
    target_present: bool,
    preview: bool = False,
) -> tuple[str, str, bool]:
    """Compute ``(tab_text, level, passive)`` for the ``Queued next`` tab header."""
    active_count = sum(1 for i in items if i.status in _ACTIVE_FOLLOWUP_STATUSES)
    has_issue = any(i.status in _ISSUE_FOLLOWUP_STATUSES for i in items)
    tab_text = f"Queued next ({active_count})" if active_count else "Queued next"
    if has_issue:
        tab_text += " ⚠"
    tab_passive = (not target_present) or preview or (not supported)
    tab_level = "error" if has_issue else "success" if active_count else "normal"
    return tab_text, tab_level, tab_passive


def followup_banner_content(target, cap, colors: dict[str, str]) -> tuple[str, bool]:
    """Return ``(content, is_markup)`` for the follow-up queue capability banner."""
    if target is None:
        return "Select a chat in Targets & actions to manage queued follow-up messages and goals.", False
    if cap.supported:
        return cap.summary, False
    return f"<span foreground='{colors['warning']}'>⚠ {escape_markup(cap.reason)}</span>", True


def followup_row_strip_content(
    items: Sequence[Any],
    active_items: Sequence[Any],
    followup_issue: str,
    colors: dict[str, str],
    original_message: str | None = None,
    original_off: bool = False,
    original_meta: str | None = None,
) -> dict[str, Any]:
    """Build markup and styling flags for the compact row follow-up strip."""
    is_error = followup_issue in _ISSUE_FOLLOWUP_STATUSES
    mode_text = followup_strip_mode_text(active_items)
    unfinished_items = [item for item in items if item.status != "sent"]
    if unfinished_items:
        header_markup = f"<b>↳ Queued next ({len(unfinished_items)})</b> · {mode_text}"
    else:
        header_markup = f"<b>↳ Follow-up history ({len(items)})</b>"
    if is_error:
        header_markup += f" · <span foreground='{colors['error']}' weight='bold'>⚠ Needs attention</span>"
    header_markup += followup_cancellation_header_note(items, colors)

    prioritized = [i for i in items if i.status != "sent"] or list(items[-3:])
    lines = []
    has_sequence = original_message is not None
    if has_sequence:
        preview = truncate_preview(original_message, max_len=54) or "(empty)"
        off = " · Off" if original_off else ""
        metadata = f" · {escape_markup(original_meta)}" if original_meta else ""
        lines.append(f"<b>#1</b> [Original message{metadata}{off}] {escape_markup(preview)}")
    offset = 1 if has_sequence else 0
    for seq_index, item in enumerate(prioritized[:max(0, 3 - offset)], 1 + offset):
        prefix = f"#{seq_index}" if item.status != "sent" else "•"
        preview = truncate_preview(item.text, max_len=54)
        badge = followup_status_badge(item.status, colors)
        lines.append(
            f"<b>{prefix}</b> [{followup_kind_label(item.kind)} · {followup_trigger_label(item.trigger)}] "
            f"{escape_markup(preview)} — {badge}"
        )
    if len(prioritized) > 3 - offset:
        lines.append(f"<i>+{len(prioritized) - (3 - offset)} more queued…</i>")

    return {
        "header_markup": header_markup,
        "items_markup": "\n".join(lines),
        "is_error": is_error,
        "tooltip": (
            "Queued follow-ups run strictly after this chat's current work finishes. "
            "Click Manage or open the Queued next tab below to add, reorder, edit, or remove items."
        ),
    }


def followup_composer_options(supports_goal: bool) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return ``(kind_options, trigger_options)`` for the follow-up composer combos."""
    wanted_kinds = [("message", "Message"), ("goal", "Goal")] if supports_goal else [("message", "Message")]
    wanted_triggers = (
        [("after_turn", "After current turn"), ("after_goal", "After current goal")]
        if supports_goal
        else [("after_turn", "After current turn")]
    )
    return wanted_kinds, wanted_triggers


def followup_item_meta_markup(item, queued_ids: Sequence[str], colors: dict[str, str]) -> str:
    """Build the Pango metadata header line for one follow-up queue list row."""
    idx_prefix = f"#{queued_ids.index(item.id) + 1} " if item.id in queued_ids else ""
    badge = followup_status_badge(item.status, colors)
    return (
        f"<b>{idx_prefix}{followup_kind_label(item.kind)}</b> · "
        f"{followup_trigger_label(item.trigger)} · {followup_mode_label(item.delivery_mode)} · {badge}"
    )


def followup_item_tooltip(item, *, native_queue_cancellation: bool | None = None) -> str:
    """Build the full hover tooltip text for one follow-up queue list row."""
    cancel_info = followup_cancellation_info(item, native_queue_cancellation=native_queue_cancellation)
    tip = (
        f"{followup_kind_label(item.kind)} "
        f"({followup_trigger_label(item.trigger)}, {followup_mode_label(item.delivery_mode)})\n"
        f"Status: {item.status}\n"
        f"Cancellation: {cancel_info.badge_text} — {cancel_info.tooltip}\n\n{item.text}"
    )
    if item.detail:
        tip += f"\n\nDetail: {item.detail}"
    return tip


def followup_item_action_flags(
    item,
    target,
    *,
    queued_ids: Sequence[str],
    editable: bool,
) -> dict[str, bool]:
    """Compute which action buttons appear (and whether they are enabled) for an item row."""
    is_queued = item.status == "queued"
    q_idx = queued_ids.index(item.id) if is_queued and item.id in queued_ids else -1
    can_push = bool(
        is_queued
        and target is not None
        and target.provider == "codex"
        and target.kind == "thread"
        and item.kind == "message"
        and item.trigger == "after_turn"
        and item.delivery_mode == "native"
    )
    return {
        "show_reorder": is_queued,
        "can_move_up": bool(editable and q_idx > 0),
        "can_move_down": bool(editable and 0 <= q_idx < len(queued_ids) - 1),
        "show_push": can_push,
        "show_retry": item.status in _ISSUE_FOLLOWUP_STATUSES,
        "show_edit": item.status in {"queued", "failed"},
        "show_stop_tracking": item.status in STOP_TRACKING_STATUSES,
        "show_delete": item.status not in STOP_TRACKING_STATUSES and item.status != "dispatching",
    }


def stop_tracking_dialog_copy(item) -> tuple[str, str, str, str]:
    """Return ``(title, heading, detail, preview)`` text for ``StopTrackingDialog``."""
    title = f"Stop tracking queued {item.kind}"
    if item.status == "native_queued":
        heading = f"Stop tracking this {item.kind} in Recharge?"
        detail = (
            "Codex does not support remote queue cancellation. "
            "Stopping tracking only removes this item from Recharge and stops status checks; "
            "Codex may still run it."
        )
    else:
        heading = f"Stop tracking this unconfirmed {item.kind}?"
        detail = (
            "Recharge cannot confirm or cancel whether this item was delivered. "
            "Stopping tracking only removes this item from Recharge; inspect the chat before re-sending."
        )
    preview = truncate_preview(item.text, max_len=120)
    return title, heading, detail, preview


def stop_tracking_feedback_message(status: str) -> str:
    """Return the warning message shown after stopping local tracking."""
    if status == "native_queued":
        return "Stopped tracking locally. Codex does not support remote cancellation, so this item may still run."
    return "Stopped tracking locally. Inspect the chat before re-sending."


def followup_list_height_for_count(
    count: int,
    row_height: int,
    *,
    max_visible: int = 5,
    padding: int = 6,
) -> int:
    """Calculate the preferred viewport height to show up to ``max_visible`` rows."""
    effective_row = row_height or 29
    return min(count, max_visible) * effective_row + padding


def clamp_followup_list_height(height: float, row_height: int, *, max_height: int = 900) -> int:
    """Clamp a user-resized follow-up list viewport height to valid bounds."""
    return int(min(max_height, max(row_height, height)))


def build_followup_item_row(
    item,
    *,
    target,
    queued_ids: Sequence[str],
    editable: bool,
    colors: dict[str, str],
    wrapped_fn,
    on_move,
    on_push,
    on_retry,
    on_edit,
    on_stop_tracking,
    on_delete,
    native_queue_cancellation: bool | None = None,
    display_ids: Sequence[str] | None = None,
):
    """Construct one GTK ``ListBoxRow`` for the follow-up queue editor list."""
    from gi.repository import Gtk, Pango

    cancel_info = followup_cancellation_info(item, native_queue_cancellation=native_queue_cancellation)
    flags = followup_item_action_flags(item, target, queued_ids=queued_ids, editable=editable)
    item_row = Gtk.ListBoxRow()
    item_row.item_id = item.id
    item_row.cancellation_info = cancel_info
    outer = Gtk.Box(spacing=6)
    outer.get_style_context().add_class("followup-item")
    if item.status in _ISSUE_FOLLOWUP_STATUSES:
        outer.get_style_context().add_class("followup-item-error")
    elif item.status in {"sent", "native_queued"}:
        outer.get_style_context().add_class("followup-item-sent")

    info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    meta = wrapped_fn()
    meta.set_markup(followup_item_meta_markup(item, queued_ids if display_ids is None else display_ids, colors))
    preview = Gtk.Label(xalign=0)
    preview.set_ellipsize(Pango.EllipsizeMode.END)
    preview.set_text(" ".join(item.text.splitlines()).strip())
    item_row.meta = meta
    item_row.preview = preview
    cancel_lbl = Gtk.Label(label=cancel_info.badge_text, xalign=0)
    cancel_lbl.set_line_wrap(True)
    cancel_lbl.set_halign(Gtk.Align.START)
    cancel_lbl.get_style_context().add_class("followup-cancel-badge")
    cancel_lbl.get_style_context().add_class(f"cancel-tone-{cancel_info.tone}")
    cancel_lbl.set_tooltip_text(cancel_info.tooltip)
    cancel_lbl.get_accessible().set_name(f"Cancellation status: {cancel_info.badge_text}")
    item_row.cancellation_label = cancel_lbl
    info.pack_start(meta, False, False, 0)
    info.pack_start(preview, False, False, 0)
    info.pack_start(cancel_lbl, False, False, 0)
    if item.detail and item.status in {"failed", "uncertain", "native_queued"}:
        detail_lbl = wrapped_fn()
        det_color = colors["error"] if item.status in _ISSUE_FOLLOWUP_STATUSES else colors["success"]
        detail_lbl.set_markup(f"<span foreground='{det_color}'>{escape_markup(item.detail)}</span>")
        info.pack_start(detail_lbl, False, False, 0)
    outer.pack_start(info, True, True, 0)

    controls = Gtk.Box(spacing=3, valign=Gtk.Align.START)
    if flags["show_reorder"]:
        up_btn = Gtk.Button.new_from_icon_name("go-up-symbolic", Gtk.IconSize.MENU)
        up_btn.get_style_context().add_class("target-info")
        up_btn.get_style_context().add_class("followup-action")
        up_btn.get_accessible().set_name("Move follow-up up")
        up_btn.set_tooltip_text("Move this queued item earlier in the sequence (Enter / Space)")
        up_btn.set_sensitive(flags["can_move_up"])
        up_btn.connect("clicked", lambda _b, iid=item.id: on_move(iid, -1))
        controls.pack_start(up_btn, False, False, 0)
        item_row.up_button = up_btn

        down_btn = Gtk.Button.new_from_icon_name("go-down-symbolic", Gtk.IconSize.MENU)
        down_btn.get_style_context().add_class("target-info")
        down_btn.get_style_context().add_class("followup-action")
        down_btn.get_accessible().set_name("Move follow-up down")
        down_btn.set_tooltip_text("Move this queued item later in the sequence (Enter / Space)")
        down_btn.set_sensitive(flags["can_move_down"])
        down_btn.connect("clicked", lambda _b, iid=item.id: on_move(iid, 1))
        controls.pack_start(down_btn, False, False, 0)
        item_row.down_button = down_btn

        if flags["show_push"]:
            push_btn = Gtk.Button.new_from_icon_name("mail-send-symbolic", Gtk.IconSize.MENU)
            push_btn.get_style_context().add_class("target-info")
            push_btn.get_style_context().add_class("followup-action")
            push_btn.get_accessible().set_name("Push to Codex native queue")
            push_btn.set_tooltip_text("Push this message into Codex's native queue now if a turn is currently running (Enter / Space)")
            push_btn.set_sensitive(editable)
            push_btn.connect("clicked", lambda _b, iid=item.id: on_push(iid))
            controls.pack_start(push_btn, False, False, 0)
            item_row.push_button = push_btn

    if flags["show_retry"]:
        retry_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.MENU)
        retry_btn.get_style_context().add_class("target-info")
        retry_btn.get_style_context().add_class("followup-action")
        retry_btn.get_accessible().set_name("Retry queued item")
        retry_btn.set_tooltip_text("Return this item to Queued after inspecting the chat (Enter / Space)")
        retry_btn.set_sensitive(editable)
        retry_btn.connect("clicked", lambda _b, iid=item.id: on_retry(iid))
        controls.pack_start(retry_btn, False, False, 0)
        item_row.retry_button = retry_btn

    if flags["show_edit"]:
        edit_btn = Gtk.Button.new_from_icon_name("document-edit-symbolic", Gtk.IconSize.MENU)
        edit_btn.get_style_context().add_class("target-info")
        edit_btn.get_style_context().add_class("followup-action")
        edit_btn.get_accessible().set_name("Edit queued item")
        edit_btn.set_tooltip_text("Edit this queued message or goal in the composer below (Enter / Space)")
        edit_btn.set_sensitive(editable)
        edit_btn.connect("clicked", lambda _b, iid=item.id: on_edit(iid))
        controls.pack_start(edit_btn, False, False, 0)
        item_row.edit_button = edit_btn

    if flags["show_stop_tracking"]:
        stop_btn = Gtk.Button(label="Stop tracking")
        stop_btn.get_style_context().add_class("target-info")
        stop_btn.get_style_context().add_class("followup-action")
        stop_btn.get_style_context().add_class("followup-remove")
        if item.status == "native_queued":
            stop_btn.get_accessible().set_name("Stop tracking item in Codex")
        else:
            stop_btn.get_accessible().set_name("Stop tracking unconfirmed item")
        stop_btn.set_tooltip_text(cancel_info.tooltip + " (Enter / Space)")
        stop_btn.set_sensitive(editable)
        stop_btn.connect("clicked", lambda _b, iid=item.id: on_stop_tracking(iid))
        controls.pack_start(stop_btn, False, False, 0)
        item_row.stop_tracking_button = stop_btn
    elif flags["show_delete"]:
        del_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.MENU)
        del_btn.get_style_context().add_class("target-info")
        del_btn.get_style_context().add_class("followup-action")
        del_btn.get_style_context().add_class("followup-remove")
        del_btn.get_accessible().set_name("Delete queued item")
        del_btn.set_tooltip_text(cancel_info.tooltip + " (Enter / Space)")
        del_btn.set_sensitive(editable)
        del_btn.connect("clicked", lambda _b, iid=item.id: on_delete(iid))
        controls.pack_start(del_btn, False, False, 0)
        item_row.delete_button = del_btn

    outer.pack_end(controls, False, False, 0)
    item_row.set_tooltip_text(followup_item_tooltip(item, native_queue_cancellation=native_queue_cancellation))
    item_row.add(outer)
    item_row.show_all()
    return item_row


def _get_stop_tracking_dialog_class():
    global _STOP_TRACKING_DIALOG_CLS
    if _STOP_TRACKING_DIALOG_CLS is not None:
        return _STOP_TRACKING_DIALOG_CLS

    from gi.repository import Gdk, GLib, Gtk

    class StopTrackingDialog(Gtk.Dialog):
        """Keyboard-accessible confirmation before stopping local tracking of a follow-up."""

        def __init__(self, parent: Gtk.Widget | None, item, *, target_title="", item_count=1):
            toplevel = parent.get_toplevel() if parent is not None else None
            transient = toplevel if isinstance(toplevel, Gtk.Window) else None
            title, heading_text, detail_text, preview_text = stop_tracking_dialog_copy(item)
            if target_title:
                title = "Remove target and local queue?"
                heading_text = f"Remove {target_title} and its queued follow-ups?"
                noun = "follow-up" if item_count == 1 else "follow-ups"
                detail_text = (f"{item_count} submitted or unconfirmed {noun} will stop being tracked locally. "
                               "This cannot cancel work already held by the provider. Unsent local follow-ups "
                               "for this target will also be deleted.")
                preview_text = ""
            super().__init__(
                title=title,
                transient_for=transient,
                modal=True,
                destroy_with_parent=True,
            )
            self.set_resizable(False)
            self.cancel_button = self.add_button("Cancel", Gtk.ResponseType.CANCEL)
            self.confirm_button = self.add_button("Remove target" if target_title else "Stop tracking", Gtk.ResponseType.OK)
            self.confirm_button.get_style_context().add_class("destructive-action")
            self.cancel_button.set_tooltip_text("Keep this target and its queue (Escape)" if target_title else "Keep tracking this item (Escape)")
            self.confirm_button.set_tooltip_text("Remove the target and local queue entries; provider work is not cancelled (Enter)" if target_title else "Remove local tracking from Recharge only (Enter)")
            self.set_default_response(Gtk.ResponseType.CANCEL)
            self.connect("key-press-event", self._on_key)

            content = self.get_content_area()
            content.set_spacing(8)
            content.set_border_width(14)
            heading = Gtk.Label(xalign=0)
            heading.set_markup(f"<b>{GLib.markup_escape_text(heading_text)}</b>")
            heading.set_line_wrap(True)
            heading.set_max_width_chars(46)
            detail = Gtk.Label(label=detail_text, xalign=0)
            detail.set_line_wrap(True)
            detail.set_max_width_chars(46)
            preview = Gtk.Label(label=preview_text, xalign=0)
            preview.set_line_wrap(True)
            preview.set_max_width_chars(46)
            preview.get_style_context().add_class("dim-label")
            content.pack_start(heading, False, False, 0)
            content.pack_start(detail, False, False, 0)
            if preview_text:
                content.pack_start(preview, False, False, 0)
            self.show_all()
            self.cancel_button.grab_focus()

        def _on_key(self, _widget, event) -> bool:
            if event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right) and not (
                event.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SHIFT_MASK)
            ):
                focused = self.get_focus()
                if focused is self.cancel_button and event.keyval == Gdk.KEY_Right:
                    self.confirm_button.grab_focus()
                    return True
                if focused is self.confirm_button and event.keyval == Gdk.KEY_Left:
                    self.cancel_button.grab_focus()
                    return True
            return False

    _STOP_TRACKING_DIALOG_CLS = StopTrackingDialog
    return StopTrackingDialog


def __getattr__(name: str):
    if name == "StopTrackingDialog":
        return _get_stop_tracking_dialog_class()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
