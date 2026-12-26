"""Pure target row formatting, filtering, quota summary, and widget helpers."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
import time

from .config import PROVIDER_LABELS, PROVIDERS, TERMINAL_PROVIDERS
from .delivery_policy import effective_limit
from .followup_ui_helpers import escape_markup, followup_outcome_level
from .quota import disabled_window_reason, quota_windows
from .status_display import BORDER_COLORS, message_status_label, status_level

PROVIDER_DISPLAY_NAMES = {
    "codex": "Codex",
    "claude": "Claude",
    "muse": "Muse Code",
    "antigravity": "Antigravity",
}


def provider_display_name(provider: str) -> str:
    """Return the compact provider label shown in the target table."""
    return PROVIDER_DISPLAY_NAMES.get(provider, provider)


def goal_row_available(kind: str, provider: str) -> bool:
    """Return True when the table row exposes the Resume goal checkbox."""
    return (
        (provider == "codex" and kind in ("thread", "new_chat"))
        or (provider == "antigravity" and kind in ("session", "new_chat"))
    )


def target_goal_toggle_allowed(target) -> bool:
    """Return True when toggling Resume goal is allowed for this target."""
    return (
        (target.provider == "codex" and target.kind == "thread")
        or (target.provider == "antigravity" and target.kind == "session")
        or (
            target.kind == "new_chat"
            and target.provider in ("codex", "antigravity")
            and bool((target.new_chat or {}).get("goal"))
        )
    )


def target_signature(targets: Iterable, text: str) -> tuple:
    """Compute the dirty-check signature for chosen targets and default prompt."""
    return (
        frozenset(
            (t.key, *t.signal_actions(), t.custom_prompt, t.prompt_limit, t.goal_limit, t.custom_prompt_once)
            for t in targets
        ),
        text,
    )


def target_matches_filter(provider_filter: str, query: str, row_values: Sequence) -> bool:
    """Return True when a target table row matches the provider filter and search query."""
    if provider_filter != "all" and row_values[16] != provider_filter:
        return False
    folded = (query or "").casefold()
    if not folded:
        return True
    if folded in message_status_label(row_values[10]).casefold():
        return True
    haystack = " ".join(str(row_values[i]) for i in (*range(1, 12), 13, 14, 16)).casefold()
    return folded in haystack


def summarize_followups(items: Iterable) -> tuple[dict[str, int], dict[str, str]]:
    """Aggregate active follow-up counts and highest-priority queue issues per target key."""
    counts: dict[str, int] = {}
    issues: dict[str, str] = {}
    for item in items:
        if item.status in {"queued", "dispatching", "native_queued"}:
            counts[item.target_key] = counts.get(item.target_key, 0) + 1
        if item.status in {"failed", "uncertain"} and issues.get(item.target_key) != "uncertain":
            issues[item.target_key] = item.status
    return counts, issues


def status_cell_presentation(
    text: str,
    *,
    is_goal: bool,
    colors: dict[str, str],
) -> tuple[str, str | None]:
    """Return ``(markup, foreground_color_or_none)`` for a status table cell."""
    level = status_level(text, goal=is_goal)
    markup = escape_markup(message_status_label(text) if not is_goal else text)
    if is_goal and text == "Complete":
        return f"<span foreground='{colors['success']}'>✓</span> " + markup, None
    return markup, (colors[level] if level != "normal" else None)


def target_title_markup(
    text: str,
    kind: str,
    followup_count: int,
    followup_issue: str,
    colors: dict[str, str],
) -> str | None:
    """Return Pango markup for decorated target titles, or ``None`` for plain text."""
    if kind not in ("window", "new_chat") and not followup_count and not followup_issue:
        return None
    dark = colors["success"] != "#137333"
    accent = "#64b5f6" if dark else "#0b57d0"
    parts = []
    if kind == "window":
        parts.append(f"<span foreground='{colors['warning']}' weight='bold'>[Window]</span> ")
    elif kind == "new_chat":
        parts.append(f"<span foreground='{accent}' weight='bold'>[New chat]</span> ")
    parts.append(escape_markup(str(text)))
    if followup_count or followup_issue:
        badge_color = colors["error"] if followup_issue in {"failed", "uncertain"} else accent
        if followup_count:
            suffix = f"  ↳ {followup_count} queued" + (" ⚠" if followup_issue in {"failed", "uncertain"} else "")
        else:
            suffix = "  ↳ Queue needs attention ⚠"
        parts.append(f"<span foreground='{badge_color}' weight='bold'>{escape_markup(suffix)}</span>")
    return "".join(parts)


def format_target_row_values(target, *, choice, is_live: bool, is_selected: bool) -> list:
    """Build the 19-column ``Gtk.ListStore`` row values for a target."""
    last_active = (
        datetime.fromtimestamp(target.last_active_at).astimezone().strftime("%Y-%m-%d, %H:%M:%S")
        if target.last_active_at
        else "Unknown"
    )
    return [
        choice.send_prompt if choice else False,
        target.title,
        target.kind,
        target.status if is_live or target.new_chat is not None else "Unavailable — saved selection",
        target.id,
        str(target.pid or ""),
        target.instance,
        target.deeplink,
        target.cwd,
        target.owner_id,
        target.task_status,
        target.goal_status,
        choice.send_goal if choice else False,
        target.project_name,
        last_active,
        target.last_active_at or 0.0,
        target.provider,
        target.key,
        is_selected,
    ]


def format_target_tooltip(row: Sequence, *, followup_count: int) -> str:
    """Build the default row tooltip text for the main target table."""
    membership = (
        "Passive target — Goal and Message are off."
        if row[18] and not (row[0] or row[12])
        else "Target — actions are enabled."
        if row[18]
        else "Not in Targets & actions."
    )
    kind_desc = {
        "window": "Desktop window (targets whichever chat is active in this window; cannot verify goal or follow-up completion)",
        "new_chat": "Queued new chat (creates a fresh chat when monitoring and quota are ready)",
    }.get(row[2], f"Chat ID ({row[2]})")
    fu_line = (
        f"\nQueued follow-ups: {followup_count} item(s) waiting to send after current work"
        if followup_count
        else ""
    )
    return (
        f"{row[1]}\nType: {kind_desc}\n{membership}{fu_line}\n"
        f"Message status: {message_status_label(row[10])}\nGoal: {row[11]}\n"
        f"Last active: {row[14]}\nID: {row[4]}\nPID: {row[5] or '—'}\n"
        f"Instance: {row[6]}\n{row[7]}\nProject: {row[13] or '—'}\n"
        f"Project path: {row[8]}\nDesktop client: {row[9]}\n"
        "Double-click or Enter to add or remove this item in Targets & actions. Removing turns its actions off."
    )


def format_selection_summary(selected_targets: Iterable, followup_counts: dict[str, int]) -> tuple[str, str]:
    """Return ``(summary_text, send_button_label)`` for the selected target set."""
    selected = list(selected_targets)
    prompts = sum(t.signal_actions()[0] for t in selected)
    goals = sum(t.signal_actions()[1] for t in selected)
    queued_next = sum(followup_counts.get(t.key, 0) for t in selected)
    count = len(selected)
    recipients = f"{count} " + ("target" if count == 1 else "targets")
    summary_text = f"{recipients} · Send message: {prompts} · Resume goal: {goals}"
    if queued_next:
        summary_text += f" · Queued next: {queued_next}"
    return summary_text + ".", f"Send now\n({goals} goals, {prompts} messages)"


def format_quota_window_markup(quota, window, colors: dict[str, str], *, now: float | None = None, label: str | None = None) -> str:
    """Format one quota rate window as Pango markup with countdown and severity color."""
    current_time = time.time() if now is None else now
    label = label or window.label or (
        "5-hour"
        if window.window_duration_mins == 300
        else "Weekly"
        if window.window_duration_mins == 10080
        else f"{window.window_duration_mins}-minute"
    )
    if getattr(window, "disabled", False):
        reason = disabled_window_reason(quota, window)
        text = escape_markup(f"{label}: disabled")
        suffix = escape_markup(f" · {reason}") if reason else ""
        return f'<span foreground="{colors["warning"]}">{text}</span>' + suffix
    if not window.resets_at:
        return escape_markup(f"{label}: {window.remaining_percent:g}% left · window not started")
    remaining = max(0, int(window.resets_at - current_time))
    days, remainder = divmod(remaining, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    countdown = (f"{days}d " if days else "") + f"{hours:02}:{minutes:02}:{seconds:02}"
    reset = time.strftime("%a %d %b %H:%M:%S", time.localtime(window.resets_at))
    text = escape_markup(f"{label}: {window.remaining_percent:g}% left")
    suffix = escape_markup(f" · resets {reset} ({countdown})")
    level = "error" if window.remaining_percent <= 0 else "warning" if window.remaining_percent <= 15 else None
    return (f'<span foreground="{colors[level]}">{text}</span>' if level else text) + suffix


def _provider_quota_row_windows(provider, quota):
    windows = quota_windows(quota)
    groups = ("Gemini", "Claude/GPT") if provider == "antigravity" else ("",)
    return [(group, *(next((w for w in windows if w.window_duration_mins == duration and
                     (not group or w.group == group or (not w.group and w.label.startswith(group + " ")))), None)
                     for duration in (300, 10080))) for group in groups]


def format_provider_quota_rows(provider, quota, colors: dict[str, str], *, now: float | None = None) -> list[tuple[str, str, str]]:
    """Keep disabled windows in fixed 5h/weekly columns without changing other periods."""
    return [(group, *(format_quota_window_markup(quota, window, colors, now=now, label=label)
                     if window is not None else f"{label}: unavailable"
                     for window, label in ((short, "5h"), (weekly, "Weekly"))))
            for group, short, weekly in _provider_quota_row_windows(provider, quota)]


def format_provider_quota_extras(provider, quota, colors: dict[str, str], *, now: float | None = None) -> str:
    """Preserve additional windows and credit availability below the shared columns."""
    shown = {id(window) for _, short, weekly in _provider_quota_row_windows(provider, quota)
             for window in (short, weekly) if window is not None}
    extras = [format_quota_window_markup(quota, window, colors, now=now) for window in quota_windows(quota)
              if id(window) not in shown]
    if quota.has_credits or quota.unlimited_credits:
        extras.append("Additional credits are available · " + ("backend still reports a limit"
            if quota.rate_limit_reached or quota.spend_control_reached else
            "usable without waiting for the included window reset"))
    return "\n".join(extras)


def format_quota_summary_markup(
    *,
    inventory_seen: bool,
    installed_providers: Sequence[str],
    quotas: dict,
    quota_errors: dict[str, str],
    quota_interval: int,
    quota_error: str,
    colors: dict[str, str],
    providers: Sequence[str] = PROVIDERS,
    include_refresh_note: bool = True,
    now: float | None = None,
) -> str:
    """Format the multi-provider quota summary block as Pango markup."""
    current_time = time.time() if now is None else now
    lines = []
    for provider in providers:
        title = "• <b>" + escape_markup(PROVIDER_LABELS.get(provider, provider)) + "</b>"
        if not inventory_seen:
            lines.append(title + ": checking installation…")
            continue
        if provider not in installed_providers:
            lines.append(title + ": not detected · see provider tab")
            continue
        if provider in TERMINAL_PROVIDERS:
            lines.append(title + ": wrapped terminal · see provider tab")
            continue
        if provider == "opencode":
            lines.append(title + ": local chats · quota per model provider · see provider tab")
            continue
        if provider == "gemini":
            lines.append(title + ": local chats · no shared quota check · see provider tab")
            continue
        quota = quotas.get(provider)
        if quota is None:
            lines.append(title + ": quota unavailable · see provider tab")
            continue
        stale = (
            f' · <span foreground="{colors["error"]}">last known quota · refresh failed</span>'
            if quota_errors.get(provider)
            else ""
        )
        lines.append(
            title
            + stale
            + " · "
            + " · ".join(format_quota_window_markup(quota, w, colors, now=current_time) for w in quota_windows(quota))
        )
        if quota.has_credits or quota.unlimited_credits:
            lines[-1] += " · Additional credits are available" + (
                " · backend still reports a limit"
                if quota.rate_limit_reached or quota.spend_control_reached
                else " · usable without waiting for the included window reset"
            )
    if include_refresh_note:
        lines.append(
            f"Quota checked per provider · automatic refresh every {quota_interval}s"
            + (" · Latest refresh failed · see provider tabs" if quota_error else "")
        )
    return "\n".join(lines)


def format_runtime_status(runtime: dict | None, *, pending_settings: bool) -> tuple[str, str, str, str]:
    """Return ``(state, details, label_level, watch_css_class)`` for the monitoring card."""
    data = runtime or {}
    alive = data.get("desktop_watch", False)
    stopping = data.get("stopping", False)
    restarting = data.get("restarting", False)
    state = (
        "Error" if data.get("watch_error") else
        "Stopping" if stopping and not restarting else
        "Reloading" if restarting or pending_settings else
        "Waiting" if data.get("watch_pause_reason") else
        "CLI" if data.get("cli_running") else
        "On" if alive else "Off"
    )
    details = (
        "The tray is not running or is unavailable."
        if runtime is None
        else data.get("watch_error")
        or data.get("watch_pause_reason")
        or (
            "Applying saved monitoring settings." if restarting or pending_settings else
            "Stopping Desktop watch." if stopping else
            "Quota recovery is managed by the CLI service." if data.get("cli_running") else
            "Desktop watch is on." if alive else "Desktop watch is off."
        )
    )
    level = "error" if state in {"Off", "Error", "Waiting"} else "success" if state == "On" else "warning"
    watch_style = "watch-off" if state in {"Off", "Error", "Waiting"} else "watch-on" if state == "On" else "watch-stopping"
    return state, details, level, watch_style


def format_inventory_status(target_count: int, warning_count: int, *, timestamp: str) -> str:
    """Format the status line beneath the main target table."""
    return (
        f"{target_count} targets · Status refreshed {timestamp} · Every 15 seconds"
        + (f" · {warning_count} warning(s); see provider tabs or program log" if warning_count else "")
    )


def evaluate_custom_message_status(
    target,
    *,
    limit_config,
    load_saved_config,
    autosave_error: str,
    apply_error: str,
    runtime: dict | None,
    watch_settings_fn,
    watch_restart_settings_fn,
) -> tuple[str, str]:
    """Determine ``(state, detail)`` for a target's custom message save/apply status."""
    if target is not None:
        reason = "Send messages is Off for this target." if not target.signal_actions()[0] else ""
        try:
            limit = effective_limit(target, "prompt", limit_config)
            if not reason and limit == 0:
                reason = "The effective message limit is 0."
        except ValueError:
            return "error", "The message limit is invalid."
        if reason:
            extra = (
                " Could not save changes: " + autosave_error if autosave_error else
                " Saved changes could not be applied: " + apply_error if apply_error else
                " The custom text is retained for when messages are enabled."
            )
            return "paused", "Message sending is paused. " + reason + extra
    if autosave_error:
        return "error", "Could not save changes: " + autosave_error
    if target is None or target.custom_prompt is None:
        return "default", "Default message is in use; no custom message is enabled."
    try:
        config = load_saved_config()
        saved = next((t for t in config.all_targets() if t.key == target.key), None)
    except Exception as exc:
        return "error", "Could not verify the saved custom message: " + str(exc)
    if saved is None or (saved.custom_prompt, saved.custom_prompt_once) != (target.custom_prompt, target.custom_prompt_once):
        return "error", "This custom message differs from saved settings; its save has not been confirmed."
    if apply_error:
        return "error", "Saved, but changes could not be applied: " + apply_error
    if runtime is None:
        return "unknown", "Saved. The tray is unavailable, so application by an active watch cannot be verified."
    if target.custom_prompt_once and runtime.get("desktop_watch") and not runtime.get("one_use_messages"):
        return "error", "Saved, but the running tray must be restarted to support Send only once messages."
    error = runtime.get("watch_error") or runtime.get("watch_pause_reason")
    if error:
        return "error", "Saved, but Desktop watch needs attention: " + error
    if runtime.get("restarting") or (
        runtime.get("desktop_watch")
        and watch_restart_settings_fn(runtime.get("watch_settings")) != watch_restart_settings_fn(watch_settings_fn(config))
    ):
        return "pending", "Saved; waiting for Desktop watch to apply these settings."
    if runtime.get("desktop_watch") and not runtime.get("live_messages") and runtime.get("watch_settings") != watch_settings_fn(config):
        return "pending", "Saved. Restart the running Recharge tray to apply default and custom message edits without reloading monitoring."
    return (
        "saved",
        (
            "Saved. Desktop watch reads the latest message when delivery starts."
            if runtime.get("live_messages")
            else "Saved and applied by Desktop watch."
        )
        if runtime.get("desktop_watch")
        else "Saved. Desktop watch is off; the custom message is ready for Send now or the next watch start.",
    )


def build_monitoring_css(colors: dict[str, str]) -> bytes:
    """Build GTK CSS rules for the monitoring card and overview labels."""
    return f"""
            frame.target-watch-frame > border {{ border: none; box-shadow: none; }}
            frame.monitoring-card > border {{ border: 2px solid; border-radius: 4px; }}
            frame.monitoring-card.watch-on > border {{ border-color: {BORDER_COLORS['success']}; }}
            frame.monitoring-card.watch-off > border {{ border-color: {BORDER_COLORS['error']}; }}
            frame.monitoring-card.watch-stopping > border {{ border-color: {BORDER_COLORS['warning']}; }}
            .overview-success {{ color: {colors['success']}; }}
            .overview-warning {{ color: {colors['warning']}; }}
            .overview-error {{ color: {colors['error']}; }}
            .overview-compact {{ font-size: .9em; }}
            .list-toolbar button {{ padding-left: 6px; padding-right: 6px; }}
            button.pause-all-active, button.provider-pause-active {{
                background-image: none;
                border: 2px solid {BORDER_COLORS['warning']};
                background-color: alpha({colors['warning']}, .18);
                color: @theme_fg_color;
                font-weight: bold;
            }}
            button.pause-all-active:hover, button.provider-pause-active:hover {{
                background-color: alpha({colors['warning']}, .28);
            }}
        """.encode()


def wrap_button_label(button) -> None:
    """Enable centered word wrapping for every ``Gtk.Label`` inside ``button``."""
    from gi.repository import Gtk, Pango

    def labels(widget):
        if isinstance(widget, Gtk.Label):
            widget.set_line_wrap(True)
            widget.set_line_wrap_mode(Pango.WrapMode.WORD)
            widget.set_max_width_chars(24)
            widget.set_justify(Gtk.Justification.CENTER)
        elif isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                labels(child)

    labels(button)


def set_overview_label(label, text: str, level: str, *, bold: bool = False) -> None:
    """Update a monitoring overview label's class, markup, and tooltip."""
    context = label.get_style_context()
    for old in ("success", "warning", "error"):
        if old != level:
            context.remove_class("overview-" + old)
    if level != "normal":
        context.add_class("overview-" + level)
    markup = ("<b>" if bold else "") + escape_markup(text) + ("</b>" if bold else "")
    if label.get_label() != markup:
        label.set_markup(markup)
    label.set_tooltip_text(text)


__all__ = [
    "PROVIDER_DISPLAY_NAMES",
    "build_monitoring_css",
    "escape_markup",
    "evaluate_custom_message_status",
    "followup_outcome_level",
    "format_inventory_status",
    "format_quota_summary_markup",
    "format_quota_window_markup",
    "format_runtime_status",
    "format_selection_summary",
    "format_target_row_values",
    "format_target_tooltip",
    "goal_row_available",
    "provider_display_name",
    "set_overview_label",
    "status_cell_presentation",
    "summarize_followups",
    "target_goal_toggle_allowed",
    "target_matches_filter",
    "target_signature",
    "target_title_markup",
    "wrap_button_label",
]
