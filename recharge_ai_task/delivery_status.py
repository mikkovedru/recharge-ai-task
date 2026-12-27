"""Load exact chats before using live task/Goal state for delivery decisions."""
from dataclasses import replace
import time
import logging

from .activity import record

LOAD_SECONDS = 8


def snapshot_statuses(snapshot, fallback=None):
    from .targets import task_status, goal_status
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    task_text = task_status(snapshot.get("task"))
    goal = snapshot.get("goal")
    if goal is not None:
        goal_text = goal_status(goal)
    elif not snapshot.get("goal_available", "goal" in snapshot):
        goal_text = "Unavailable"
    elif snapshot.get("goal_current") is False:
        # A null owner snapshot can mean that its cached thread state has not
        # hydrated the Goal. Preserve a known persisted status; otherwise keep
        # the answer unavailable instead of claiming that no Goal exists.
        goal_text = getattr(fallback, "goal_status", None) or "Unavailable"
    else:
        goal_text = "No goal"
    return task_text, goal_text


def with_snapshot(target, snapshot):
    if not isinstance(snapshot, dict) or not snapshot:
        return target
    task_text, goal_text = snapshot_statuses(snapshot, target)
    if hasattr(target, "with_snapshot") and hasattr(target, "snapshot"):
        return target.with_snapshot(replace(target.snapshot, task_status=task_text, goal_status=goal_text))
    return replace(target, task_status=task_text, goal_status=goal_text)


def status_summary(target, *, snapshot=None):
    from .status_display import message_status_label
    if isinstance(snapshot, dict) and snapshot:
        task_text, goal_text = snapshot_statuses(snapshot, target)
        if snapshot.get("goal_source") == "persisted":
            goal_text += " (saved Goal state; Codex view not loaded)"
    else:
        task_text = getattr(target, "task_status", None) or "Unavailable"
        goal_text = getattr(target, "goal_status", None) or "Unavailable"
    if goal_text == "Usage limited":
        goal_text = "Stopped by quota"
    label = message_status_label(task_text)
    message_part = f"{label} ({task_text})" if label != task_text else label
    return f"Message status: {message_part}; Goal status: {goal_text}"


def format_delivery_outcome(result):
    """Format a ``DeliveryResult`` outcome and any per-action outcomes."""
    from .domain.outcomes import derive_delivery_outcome
    outcome = getattr(result, "outcome", None)
    if outcome is None:
        outcome = derive_delivery_outcome(
            success=bool(getattr(result, "success", False)),
            retryable=bool(getattr(result, "retryable", True)),
            skipped=bool(getattr(result, "skipped", False)),
            uncertain=bool(getattr(result, "uncertain", False)),
            terminal_state=str(getattr(result, "terminal_state", "") or ""),
        )
    parts = [f"{item.action}: {item.outcome.value}" for item in getattr(result, "action_outcomes", ())]
    return f"{outcome.value} ({', '.join(parts)})" if parts else outcome.value


def append_status(detail, target, *, snapshot=None):
    summary = status_summary(target, snapshot=snapshot)
    text = str(detail or "").strip()
    if not text:
        return summary
    if "Message status:" in text or "Message/task status:" in text:
        return text
    return f"{text} [{summary}]"


def known(snapshot):
    task = snapshot.get("task") if isinstance(snapshot, dict) else None
    kind = task.get("type") if isinstance(task, dict) else None
    goal_known = snapshot.get("goal_available", "goal" in snapshot) if isinstance(snapshot, dict) else False
    return bool(isinstance(kind, str) and kind.strip() and kind not in
                {"notLoaded", "Unavailable", "unavailable", "unknown"} and goal_known)


def log_decision(target, snapshot, decision, *, source="automatic", action="decision", status="checking"):
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    task = snapshot.get("task")
    goal = snapshot.get("goal")
    task_text, goal_text = snapshot_statuses(snapshot, target)
    raw_task = task.get("type") if isinstance(task, dict) else None
    goal_source = " (saved Goal state; Codex view not loaded)" if snapshot.get("goal_source") == "persisted" else ""
    detail = f"Message/task status: {task_text} ({raw_task or 'unavailable'}); Goal status: {goal_text}{goal_source} ({goal or 'none'}). Decision: {decision}"
    record(target, source, action, status, detail)
    logging.getLogger("recharge-ai-task.delivery").info("[%s] %s [%s]: %s", target.provider, target.title, target.id, detail)


def load_status(desktop, target, owner, *, open_chat, find_owner, source="automatic", timeout=None):
    """One exact-ID open, then bounded hydration/owner checks; never send blind."""
    snapshot = {}
    last_error = "status not loaded"
    try:
        snapshot = desktop.status_snapshot(target.id, owner)
        if known(snapshot):
            return owner, snapshot
    except Exception as exc:
        last_error = str(exc) or type(exc).__name__
    read_error = last_error
    log_decision(target, snapshot, "load the exact chat and read its live status before deciding", source=source, action="status")
    try:
        open_chat(target)
        deadline = time.monotonic() + (LOAD_SECONDS if timeout is None else timeout)
        while True:
            try:
                owner = find_owner(target.id)
                snapshot = desktop.status_snapshot(target.id, owner)
                if known(snapshot):
                    return owner, snapshot
                last_error = "live task or Goal status is still unavailable/not loaded"
            except Exception as exc:
                last_error = str(exc) or type(exc).__name__
            if time.monotonic() >= deadline:
                break
            time.sleep(.1)
    except Exception as exc:
        last_error = read_error + "; could not load chat: " + (str(exc) or type(exc).__name__)
    detail = "Live task/Goal status unavailable after attempting to load the chat; no signal sent: " + last_error
    log_decision(target, snapshot, detail, source=source, status="failed")
    raise RuntimeError(detail)
