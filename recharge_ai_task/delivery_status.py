"""Load exact chats before using live task/Goal state for delivery decisions."""
import time
import logging

from .activity import record

LOAD_SECONDS = 8


def known(snapshot):
    task = snapshot.get("task") if isinstance(snapshot, dict) else None
    kind = task.get("type") if isinstance(task, dict) else None
    goal_known = snapshot.get("goal_available", "goal" in snapshot) if isinstance(snapshot, dict) else False
    return bool(isinstance(kind, str) and kind.strip() and kind not in
                {"notLoaded", "Unavailable", "unavailable", "unknown"} and goal_known)


def log_decision(target, snapshot, decision, *, source="automatic", action="decision", status="checking"):
    from .targets import task_status, goal_status
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    task = snapshot.get("task")
    goal = snapshot.get("goal")
    task_text = task_status(task)
    goal_text = (goal_status(goal) if goal is not None else "No goal") if snapshot.get("goal_available", "goal" in snapshot) else "Unavailable"
    raw_task = task.get("type") if isinstance(task, dict) else None
    detail = f"Message/task status: {task_text} ({raw_task or 'unavailable'}); Goal status: {goal_text} ({goal or 'none'}). Decision: {decision}"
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
