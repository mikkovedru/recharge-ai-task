"""Cached target eligibility for display; the sender still verifies live state."""
from dataclasses import dataclass, replace
from pathlib import Path

from .delivery_policy import Usage, effective_limit
from .domain.statuses import (
    GOAL_PROTECTED_STATUSES,
    TaskStatus,
    parse_task_status,
    parse_task_statuses,
)
from .status_display import continuation_allowed

_CODEX_READABLE_TASK_STATUSES = frozenset({
    TaskStatus.ACTIVE,
    TaskStatus.RUNNING,
    TaskStatus.WAITING_FOR_APPROVAL,
    TaskStatus.WAITING_FOR_INPUT,
    TaskStatus.IDLE,
    TaskStatus.ERROR,
})
_CODEX_READABLE_GOAL_STATUSES = frozenset({
    TaskStatus.ACTIVE,
    TaskStatus.PAUSED,
    TaskStatus.STOPPED_BY_QUOTA,
    TaskStatus.BUDGET_LIMITED,
    TaskStatus.BLOCKED,
    TaskStatus.COMPLETED,
    TaskStatus.NO_GOAL,
    TaskStatus.ERROR,
})


@dataclass(frozen=True)
class ActionReadiness:
    action: str
    state: str
    reason: str
    issue: str = ""
    warning: str = ""

    @property
    def ready(self):
        return self.state == "ready"


@dataclass(frozen=True)
class RecipientReadiness:
    actions: tuple[ActionReadiness, ...]

    @property
    def ready(self):
        return any(action.ready for action in self.actions)


def target_health(target, readiness, *, queued_followups=0, followup_issue=""):
    """One eligible action (or active follow-up queue) keeps the target healthy; each action retains its issue."""
    if followup_issue in {"failed", "uncertain"}:
        return False
    running_goal = (
        parse_task_status(target.goal_status) == TaskStatus.ACTIVE
        and parse_task_status(target.task_status) in {TaskStatus.RUNNING, TaskStatus.IDLE, TaskStatus.WAITING_FOR_INPUT}
    )
    if any(not action.warning and (action.ready or
           running_goal and action.action == "goal" and action.issue in {"goal_status", "task_status"})
           for action in readiness.actions):
        return True
    if queued_followups > 0 and not readiness.actions:
        from .followup_queue import provider_queue_capability
        return provider_queue_capability(target).supported and not target.status.startswith("Unavailable")
    return False


def _message_readiness(target, *, manual):
    """Preview the Codex sender's gates without treating cached state as verified."""
    ready = "Ready to send message"
    if target.kind == "thread" and target.provider == "codex":
        ready = "Ready to verify live state and send message"
        task, goal = target.task_status, target.goal_status
        task_parts = parse_task_statuses(task) if isinstance(task, str) and task.strip() else ()
        if not task_parts or any(part not in _CODEX_READABLE_TASK_STATUSES for part in task_parts):
            return ActionReadiness("prompt", "uncertain",
                "Message status is not loaded or recognized; Recharge will load and verify live task and Goal state before deciding", "task_status")
        parsed_goal = parse_task_status(goal)
        if parsed_goal not in _CODEX_READABLE_GOAL_STATUSES:
            return ActionReadiness("prompt", "uncertain",
                "Goal status is unavailable or unrecognized; Recharge will load and verify live task and Goal state before deciding", "goal_status")
        if not manual and parsed_goal in (GOAL_PROTECTED_STATUSES | {TaskStatus.PAUSED}):
            return ActionReadiness("prompt", "passive",
                f"Goal {goal.lower()} — automatic Message skipped; Send now may send after live verification", "goal_status")
        if not manual and not continuation_allowed(task):
            return ActionReadiness("prompt", "passive",
                f"Task {task.lower()} — automatic Message skipped; Send now may steer after live verification", "task_status")
    elif target.kind == "session" and target.provider == "antigravity":
        task, goal = target.task_status, target.goal_status
        parsed_task = parse_task_status(task)
        parsed_goal = parse_task_status(goal)
        if not manual and parsed_goal in {TaskStatus.COMPLETED, TaskStatus.PAUSED}:
            return ActionReadiness("prompt", "passive",
                f"Goal {goal.lower()} — automatic Message skipped; Send now may send after live verification", "goal_status")
        if not manual and parsed_task in {TaskStatus.RUNNING, TaskStatus.STOPPING}:
            return ActionReadiness("prompt", "passive",
                f"Task {task.lower()} — automatic Message skipped; Send now may send after live verification", "task_status")
    return ActionReadiness("prompt", "ready", ready)


def recipient_readiness(target, config, usage, message, *, manual=False, ledger_error=""):
    """Preview action allowances independently while respecting sender state gates."""
    prompt, goal = target.signal_actions()
    if target.new_chat is not None:
        from .queued_chats import snapshot
        queued = snapshot(target.key)
        if not queued or queued["phase"] != "started":
            phase = (queued or {}).get("phase", "missing")
            issue = "uncertain" if phase in {"uncertain", "missing", "launched"} else "queued"
            reason = target.status if issue == "uncertain" else "Queued new chat — creation and instructions require monitoring, verified quota and the grace period; Send now does not start it"
            return RecipientReadiness(tuple(ActionReadiness(action, "uncertain" if issue == "uncertain" else "passive", reason, issue)
                for action, enabled in (("goal", goal), ("prompt", prompt)) if enabled))
    prompt_limit = effective_limit(target, "prompt", config) if prompt else 0
    empty_message = prompt and not message.strip() and (prompt_limit is None or
        usage.get((target.key, "prompt"), Usage()).used < prompt_limit)
    if prompt and goal and not empty_message:
        goal_preview = recipient_readiness(replace(target, send_prompt=False, send_goal=True),
            config, usage, message, manual=manual, ledger_error=ledger_error)
        message_preview = recipient_readiness(replace(target, send_prompt=True, send_goal=False),
            config, usage, message, manual=manual, ledger_error=ledger_error)
        return RecipientReadiness(goal_preview.actions + message_preview.actions)
    actions = [key for key, enabled in (("goal", goal), ("prompt", prompt)) if enabled]
    if not actions:
        return RecipientReadiness(())
    notes = {}
    for action in actions:
        count = usage.get((target.key, action), Usage())
        if count.uncertain:
            notes[action] = f"{count.uncertain} earlier {action} action(s) are unconfirmed and count as used. Check the chat before retrying or resetting counts."

    def result(values):
        return RecipientReadiness(tuple(replace(value, warning=notes.get(value.action, "")) for value in values))

    def all_actions(state, reason, issue):
        return result([ActionReadiness(action, state, reason, issue) for action in actions])

    if ledger_error:
        return all_actions("uncertain", "Allowances unavailable — delivery blocked. " + ledger_error, "allowance")
    limits = {action: effective_limit(target, action, config) for action in actions}
    reached = {action for action, limit in limits.items() if limit is not None
               and usage.get((target.key, action), Usage()).used >= limit}
    if "goal" in reached:
        return all_actions("blocked", "Goal limit reached; reset counts or change the limit", "allowance")
    values = {}
    if "prompt" in reached:
        values["prompt"] = ActionReadiness("prompt", "blocked", "Message limit reached; reset counts or change the limit", "allowance")
    elif prompt and not message.strip():
        return all_actions("blocked", "Message is empty; enter a default or custom message", "message")

    eligible = [action for action in actions if action not in values]
    if not eligible:
        return result([values[action] for action in actions])

    def remaining(state, reason, issue):
        values.update({action: ActionReadiness(action, state, reason, issue) for action in eligible})
        return result([values[action] for action in actions])

    if target.kind == "thread" and target.desktop_available is False:
        if config.launch_codex_desktop and target.instance and Path(target.instance).is_absolute():
            return remaining("uncertain", "Codex desktop is not reachable; automatic launch will be attempted before delivery. Goal also needs native accessibility in the desktop.", "desktop_start")
        return remaining("blocked", target.routing_error or
            "Codex desktop unavailable — open the desktop app for this profile and refresh before sending", "desktop")
    if target.kind == "session":
        missing_cwd = bool(target.cwd) and not Path(target.cwd).is_dir()
        if target.provider != "antigravity":
            missing_cwd = not target.cwd or not Path(target.cwd).is_dir()
        if not target.endpoint or not Path(target.endpoint).is_file() or missing_cwd:
            return remaining("blocked", "Local chat transcript or project directory is unavailable; refresh", "routing")
        if goal and target.provider != "antigravity":
            return remaining("blocked", "Native Goal activation is only available for Codex and Antigravity chats", "routing")
    elif target.kind == "thread":
        if not target.endpoint:
            return remaining("blocked", "Desktop routing unavailable; open Codex and refresh", "routing")
        if goal and (not target.instance or Path(target.endpoint).resolve() != (Path(target.instance) / "ipc/ipc.sock").resolve()):
            return remaining("blocked", "Goal routing does not match this Codex profile; refresh", "routing")
    elif target.kind == "window":
        if goal:
            return remaining("blocked", "Goal requires a chat ID; disable Resume goal or choose a chat", "routing")
        if target.pid is None:
            return remaining("blocked", "Window process unavailable; refresh before sending", "routing")
    else:
        return remaining("blocked", "Unsupported target type", "routing")
    if target.status.startswith("Unavailable"):
        return remaining("uncertain", "Target unavailable at last refresh; open Codex and refresh", "routing")
    if goal:
        goal_status, task_status = target.goal_status, target.task_status
        parsed_goal = parse_task_status(goal_status)
        parsed_task = parse_task_status(task_status)
        if not goal_status or parsed_goal == TaskStatus.UNAVAILABLE:
            return remaining("uncertain", "Goal status unavailable; delivery needs live verification", "goal_status")
        if not continuation_allowed(goal_status, goal=True, manual=manual):
            reason = ("Paused — automatic recovery respects intentional pauses; Send now may resume" if parsed_goal == TaskStatus.PAUSED else
                      f"{goal_status} — no Goal activation")
            values["goal"] = ActionReadiness("goal", "passive", reason, "goal_status")
        elif not task_status or parsed_task == TaskStatus.UNAVAILABLE:
            return remaining("uncertain", "Task status unavailable; delivery needs live verification", "task_status")
        elif not continuation_allowed(task_status, manual=manual):
            values["goal"] = ActionReadiness("goal", "passive", f"Task {task_status.lower()} — automatic Goal skipped", "task_status")
        elif parsed_goal == TaskStatus.ACTIVE:
            values["goal"] = ActionReadiness("goal", "passive", "Already active — no Goal activation needed", "goal_status")
        else:
            values["goal"] = ActionReadiness("goal", "ready", "Ready to verify/resume Goal")
    if prompt and "prompt" not in values:
        values["prompt"] = _message_readiness(target, manual=manual)
    return result([values[action] for action in actions])
