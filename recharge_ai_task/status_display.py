"""Display semantics shared by status cells, tooltips, and the message log."""

from math import ceil

from .domain.statuses import (
    ACTIVE_TASK_STATUSES,
    TaskStatus,
    parse_task_status,
    status_label,
)

_MESSAGE_KNOWN_TASK_STATUSES = frozenset({
    TaskStatus.ACTIVE,
    TaskStatus.RUNNING,
    TaskStatus.WAITING_FOR_APPROVAL,
    TaskStatus.WAITING_FOR_INPUT,
    TaskStatus.IDLE,
    TaskStatus.ERROR,
    TaskStatus.STOPPED_BY_QUOTA,
    TaskStatus.NOT_LOADED,
    TaskStatus.DESKTOP_UNAVAILABLE,
    TaskStatus.SAVED,
    TaskStatus.UNAVAILABLE,
})

COLORS = {"success": "#137333", "warning": "#8a6200", "error": "#b3261e"}
BORDER_COLORS = {"success": "#198038", "warning": "#e0b400", "error": "#c62828"}
DARK_COLORS = {"success": "#73d99b", "warning": "#ffd166", "error": "#ff8a80"}
TARGET_BORDER_BACKING = "#000000"


def target_border_colors(widget):
    return {**status_colors(widget), "warning": "#ffd43b"}


def draw_target_border(cr, widget, y, height, level, *, inset=0):
    """Paint a four-pixel state stripe with one-pixel contrast keylines."""
    y += inset
    height = max(0, height - 2 * inset)
    cr.save()
    for color, x, width in ((TARGET_BORDER_BACKING, 0, 6), (target_border_colors(widget)[level], 1, 4)):
        cr.set_source_rgb(*(int(color[index:index+2], 16)/255 for index in (1, 3, 5)))
        cr.rectangle(x, y, width, height)
        cr.fill()
    cr.restore()


def status_colors(widget):
    if widget is None:
        return COLORS
    context = widget.get_style_context()
    found,color = context.lookup_color("theme_bg_color")
    if found:
        dark = .2126*color.red + .7152*color.green + .0722*color.blue < .5
    else:
        color = context.get_background_color(0)
        if color.alpha > .5:
            dark = .2126*color.red + .7152*color.green + .0722*color.blue < .5
        else:
            color = context.get_color(0)
            dark = .2126*color.red + .7152*color.green + .0722*color.blue > .7
    return DARK_COLORS if dark else COLORS


def overview_status_level(text):
    """Color only the explicitly highlighted overview messages."""
    if text.startswith("Desktop monitoring is off."):
        return "error"
    if text.startswith(("No send scheduled", "Updating", "Checking")):
        return "warning"
    if text.startswith(("Next reset forecast", "Forecast")):
        return "success"
    return "normal"


def watch_check_summary(runtime, now):
    """Describe the worker's next check without predicting task recovery."""
    if runtime is None:
        return "Unavailable", "The tray could not be reached."
    if runtime.get("stopping"):
        return "Stopping…", "Pending monitoring is being stopped."
    if runtime.get("restarting"):
        return "Updating…", "Applying saved monitoring settings."
    if runtime.get("watch_error"):
        return "Needs attention", "See the activity messages below."
    if runtime.get("watch_pause_reason"):
        return "Waiting", "Choose valid targets and signal settings."
    if runtime.get("cli_running"):
        return "CLI mode", "Quota recovery is managed in the terminal."
    if not runtime.get("desktop_watch"):
        return "—", "Desktop monitoring is off."
    progress = runtime.get("watch_progress") or {}
    phase = progress.get("phase")
    if phase == "checking_quota":
        return "Checking…", "Reading current quota availability."
    if phase == "delivering":
        return "Sending…", "Delivering the selected signals."
    reasons = {"waiting_quota": "Waiting for quota; early resets and added usable credits are checked too.",
               "quota_unavailable": "Quota could not be read; checking again.",
               "grace_period": "Quota is available; retaining the grace period.",
               "retry_pending": "A confirmed delivery failure is waiting for retry.",
               "monitoring": "Watching for quota changes."}
    if phase == "grace_period" and isinstance(progress.get("recovery_at"),(int,float)):
        remaining=max(0,ceil(progress["recovery_at"]-now))
        hours,remainder=divmod(remaining,3600)
        minutes,seconds=divmod(remainder,60)
        countdown=f"{hours:02}:{minutes:02}:{seconds:02}" if hours else f"{minutes:02}:{seconds:02}"
        return f"Send in {countdown}", "Quota recovered; grace is measured from observed availability, including early resets."
    due = progress.get("next_check_at")
    if phase not in reasons or not isinstance(due, (int, float)):
        return "Waiting…", "Waiting for a monitoring update."
    seconds = max(0, ceil(due - now))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    countdown = f"{hours:02}:{minutes:02}:{seconds:02}" if hours else f"{minutes:02}:{seconds:02}"
    return (f"In {countdown}" if due > now else "Due now"), reasons[phase]


def send_schedule_summary(runtime, now, grace_seconds=0):
    """Separate a forecast quota reset from a confirmed recovery send time."""
    from datetime import datetime

    zero = "0 messages · 0 Goal activations"
    if runtime is None:
        return "Schedule unavailable", "The tray could not be reached; no send time is confirmed.", zero
    for flag, title, detail in (
        ("stopping", "Stopping…", "Automatic sending is stopping."),
        ("restarting", "Updating…", "Applying saved settings; waiting for the replacement worker."),
        ("watch_error", "Monitoring needs attention", str(runtime.get("watch_error", ""))),
        ("watch_pause_reason", "Monitoring is waiting", str(runtime.get("watch_pause_reason", "")))):
        if runtime.get(flag):
            return title, detail, zero
    if not runtime.get("desktop_watch"):
        return "No send scheduled", "Desktop monitoring is off.", zero
    progress = runtime.get("watch_progress") or {}
    if not progress:
        return "Waiting for worker schedule", "No scheduling update received; restart an older tray build.", zero
    if progress.get("count_error"):
        return "Allowances unavailable", progress["count_error"], "Action counts unavailable"
    pending = progress.get("pending_cycle", bool(progress.get("pending_recipients")))
    prefix_key = "pending" if pending else "selected"
    recipients = progress.get(prefix_key + "_recipients", 0)
    if not recipients:
        return ("No eligible actions" if pending or "selected_recipients" in progress else "No send scheduled",
                "Check selected actions and remaining allowances." if pending or "selected_recipients" in progress else "Watching for quota recovery.", zero)
    counts = (f"{'Up to' if pending else 'Selected, up to'} {progress.get(prefix_key + '_messages', 0)} messages · "
              f"{progress.get(prefix_key + '_goals', 0)} Goal activations · {recipients} targets")
    phase = progress.get("phase")
    updated = progress.get("updated_at")
    if isinstance(updated, (int, float)) and now > max(updated + 45, (progress.get("next_check_at") or updated) + 10):
        return "Worker update overdue", "Send time unconfirmed; waiting for monitoring to respond.", counts
    if phase == "delivering":
        return "Sending now", "Live status and allowance rules apply.", counts
    if phase == "quota_unavailable":
        return "Waiting for usable quota", "Quota could not be read; send time unconfirmed.", counts
    confirmed = progress.get("next_check_at") if phase == "retry_pending" else progress.get("recovery_at")
    forecast = progress.get("expected_reset_at")
    if pending and isinstance(confirmed, (int, float)):
        due, prefix = confirmed, "Retry" if phase == "retry_pending" else "Send"
    elif isinstance(forecast, (int, float)):
        due = forecast + progress.get("grace_seconds", grace_seconds)
        prefix = "Forecast" if pending else "Next reset forecast"
    else:
        return "Waiting for usable quota" if pending else "Watching quota", "Send time is not known yet.", counts
    remaining = max(0, ceil(due - now))
    hours, rest = divmod(remaining, 3600)
    minutes, seconds = divmod(rest, 60)
    timer = f"{hours:02}:{minutes:02}:{seconds:02}"
    when = datetime.fromtimestamp(due).strftime("%Y-%m-%d %H:%M:%S")
    detail = (f"In {timer}" if remaining else "Due; checking usable quota") if prefix in {"Send", "Retry"} else (
        f"In {timer} · may send earlier" if remaining else "Awaiting usable quota; forecast passed")
    if not pending:
        detail += " · sends require quota recovery"
    return f"{prefix}: {when}", detail, counts


TASK_STATES = {
    "Active": ("success", "Codex is processing a turn. Automatic messages skip active turns. Send now can add text after live verification."),
    "Running": ("success", "Codex is processing a turn. Automatic messages skip active turns. Send now can add text after live verification."),
    "Waiting for approval": ("warning", "The current turn needs approval. Automatic messages skip active turns. Review the approval in Codex; Send now can add text after live verification."),
    "Waiting for input": ("warning", "The current turn needs your reply. Automatic messages skip active turns. Answer any structured prompt in Codex; Send now can add text after live verification."),
    "Idle": ("normal", "No turn is running. A selected message can start a new turn in the chat."),
    "Error": ("error", "The provider reported a turn error, which can follow quota exhaustion. Recharge still attempts a selected message."),
    "Stopped by quota": ("warning", "The last turn stopped because the provider reported quota exhaustion. Recharge checks current provider quota before automatic continuation."),
    "Not loaded": ("warning", "The saved chat is not loaded in the queried backend. Recharge first opens the exact chat and reads its live task and Goal state. If verification fails, no signal is sent."),
    "Desktop unavailable": ("error", "Codex desktop cannot be reached for this profile. Neither Goal nor Message can be delivered. Open the selected chat to launch the registered desktop app, wait for it to load, then refresh and retry."),
    "Saved": ("normal", "This provider exposes a saved local session. Recharge checks the session and project before sending."),
    "Unavailable": ("warning", "The current turn state could not be read. Recharge loads and verifies Codex chat state before deciding; unreadable state blocks delivery."),
}
MESSAGE_LABELS = {
    "Active": "Turn in progress", "Running": "Turn in progress",
    "Waiting for approval": "Approval needed", "Waiting for input": "Reply needed",
    "Idle": "No active turn", "Error": "Turn error", "Not loaded": "Chat not loaded",
    "Saved": "Saved session", "Unavailable": "Status unavailable",
}
UNKNOWN_MESSAGE_STATUS = "The provider reported a status this version does not recognize. Recharge verifies live state before deciding; unreadable state blocks delivery."
MESSAGE_STATUS_NOTE = (
    "These columns describe the displayed activity state, not permission to send. Codex delivery verifies live task and Goal state first. "
    "Automatic messages also skip paused, complete, blocked or budget-limited Goals and wait for quota recovery. "
    "Both modes check the destination and allowance. Queued new chats require monitoring and verified quota, including for Send now."
)


def message_status_label(value):
    return " / ".join(MESSAGE_LABELS.get(part, part) for part in value.split(" / "))


def message_status_detail(value):
    return "\n".join(TASK_STATES.get(part, ("warning", UNKNOWN_MESSAGE_STATUS))[1]
                     for part in value.split(" / "))


def message_status_rows():
    rows = {message_status_label(value): detail for value, (_level, detail) in TASK_STATES.items()}
    return [*rows.items(), ("Other / new statuses", UNKNOWN_MESSAGE_STATUS)]


def message_delivery_rule(value, *, manual=False):
    """Explain one activity column without bypassing live Goal verification."""
    parsed = parse_task_status(value)
    if parsed == TaskStatus.DESKTOP_UNAVAILABLE:
        return "Needs desktop", "error"
    if parsed in {TaskStatus.NOT_LOADED, TaskStatus.UNAVAILABLE} or value == "Other / new statuses":
        return "Load & verify", "warning"
    parts = [parse_task_status(part) for part in value.split(" / ")]
    if not manual and any(part in ACTIVE_TASK_STATUSES for part in parts):
        return "Skip active turn", "error"
    if any(part not in _MESSAGE_KNOWN_TASK_STATUSES for part in parts):
        return "Verify status", "warning"
    return "Verify & send", "success"


GOAL_STATES = {
    "Error": ("error", "Codex reports a goal error. Native Goal activation can still be attempted after quota recovers; it must be verified live."),
    "Active": ("success", "The goal is enabled and may continue automatically. Message status shows current chat activity."),
    "Paused": ("warning", "The goal is intentionally paused. Manual Goal signals may resume it; quota recovery leaves it paused."),
    "Stopped by quota": ("warning", "Codex saved this goal as stopped after quota exhaustion. This is the reason it stopped, not current account quota. It remains stopped until resumed, even after quota becomes available. See provider monitoring for current quota."),
    "Budget limited": ("error", "The goal reached its own token budget. A continuation signal does not override this limit."),
    "Blocked": ("error", "The goal cannot make progress without user input or an external change."),
    "Complete": ("normal", "Codex marked the goal achieved. A continuation signal does not reopen it."),
    "No goal": ("normal", "This chat has no saved goal."),
    "Unavailable": ("warning", "The goal state could not be read; this does not mean there is no goal."),
}


def status_level(value, *, goal=False):
    if goal and parse_task_status(value) == TaskStatus.STOPPED_BY_QUOTA:
        value = status_label(TaskStatus.STOPPED_BY_QUOTA)  # Previously saved display labels.
    states = GOAL_STATES if goal else TASK_STATES
    # A task may simultaneously need approval and input.
    parts = value.split(" / ")
    levels = [states.get(part, ("warning", ""))[0] for part in parts]
    return next((level for level in ("error", "warning", "success") if level in levels), "normal")


def status_tooltip(value, *, goal=False):
    if not goal:
        automatic = message_delivery_rule(value)[0]
        manual = message_delivery_rule(value, manual=True)[0]
        return (f"Message status\n{message_status_label(value)}\n{message_status_detail(value)}\n"
                f"Automatic Message: {automatic}\nSend now Message: {manual}\n{MESSAGE_STATUS_NOTE}")
    if goal and parse_task_status(value) == TaskStatus.STOPPED_BY_QUOTA:
        value = status_label(TaskStatus.STOPPED_BY_QUOTA)
    states = GOAL_STATES if goal else TASK_STATES
    detail = states.get(value,("normal","Unrecognized status: allowed by default."))[1]
    automatic = "Continue" if continuation_allowed(value,goal=goal) else "Skip / unavailable"
    manual = "Continue" if continuation_allowed(value,goal=goal,manual=True) else "Skip / unavailable"
    return (f"{'Goal' if goal else 'Task'} statuses\n{value}: {detail}\n"
            f"Automatic Goal: {automatic}\nSend now Goal: {manual}\n"
            "Other nonempty new statuses are allowed. Message-only ignores task/Goal gates; a live desktop connection is still required.")


def continuation_allowed(value, *, goal=False, manual=False):
    from .recovery_rules import goal_allowed, task_allowed
    parsed = parse_task_status(value)
    if parsed in {TaskStatus.UNAVAILABLE, TaskStatus.DESKTOP_UNAVAILABLE} or (goal and parsed == TaskStatus.NO_GOAL):
        return False
    if goal:
        return goal_allowed(value, manual=manual)
    return task_allowed(value, manual=manual)


def status_rows(*, goal=False):
    states = GOAL_STATES if goal else TASK_STATES
    rows = [(value, continuation_allowed(value,goal=goal), continuation_allowed(value,goal=goal,manual=True), detail)
            for value, (_level,detail) in states.items()]
    rows.append(("Other / new statuses",True,True,"Nonempty unrecognized statuses are allowed by default. Native verification still applies."))
    return sorted(rows,key=lambda row:(not row[1],row[0]))
