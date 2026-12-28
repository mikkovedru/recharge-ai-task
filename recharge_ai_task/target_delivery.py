"""Deliver once per explicit target; retain individual failures for retry."""
from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from dataclasses import dataclass, replace
from contextlib import contextmanager

from .codex_ipc import DesktopIPC
from .domain.errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    ProfileMismatch,
    ProviderUnavailable,
    RechargeError,
    SessionBusy,
    UnsupportedCapability,
    classify_execution_error,
)
from .domain.outcomes import (
    ActionOutcome,
    DeliveryOutcome,
    derive_delivery_outcome,
    outcome_to_flags,
)
from .domain.statuses import (
    GOAL_PROTECTED_STATUSES,
    TaskStatus,
    parse_task_status,
)
from .domain.timeouts import CODEX_IPC_TIMEOUTS
from .targets import Target, discover_windows
from .activity import target_label
from .recovery_rules import goal_allowed, task_allowed, valid_status, activation_verified
from .delivery_policy import ActionBudget, LimitReached, UsageLedger, effective_message, EmptyMessageDraft
from .delivery_recovery import user_facing_uncertain_detail

_log = logging.getLogger("recharge-ai-task.delivery")


_ACTIVITY_STATUS_BY_OUTCOME = {
    DeliveryOutcome.ACCEPTED: "verified",
    DeliveryOutcome.ALREADY_SATISFIED: "skipped",
    DeliveryOutcome.TEMPORARILY_WITHHELD: "failed",
    DeliveryOutcome.PERMANENTLY_REJECTED: "failed",
    DeliveryOutcome.UNCERTAIN: "uncertain",
    DeliveryOutcome.CANCELLED: "skipped",
}


@dataclass(frozen=True)
class DeliveryResult:
    target: Target
    success: bool = False
    detail: str = ""
    retryable: bool = True
    skipped: bool = False
    completed_actions: tuple[str, ...] = ()
    uncertain: bool = False
    terminal_state: str = ""
    outcome: DeliveryOutcome | None = None
    action_outcomes: tuple[ActionOutcome, ...] = ()
    prompt_accepted_at: float | None = None

    def __post_init__(self) -> None:
        if self.outcome is None:
            derived = derive_delivery_outcome(
                success=self.success,
                retryable=self.retryable,
                skipped=self.skipped,
                uncertain=self.uncertain,
                terminal_state=self.terminal_state,
            )
            object.__setattr__(self, "outcome", derived)
        else:
            normalized = DeliveryOutcome(self.outcome)
            object.__setattr__(self, "outcome", normalized)
            for name, value in outcome_to_flags(normalized).items():
                object.__setattr__(self, name, value)
        if not isinstance(self.action_outcomes, tuple):
            object.__setattr__(self, "action_outcomes", tuple(self.action_outcomes))


class DeliverySkipped(RuntimeError):
    """A verified live state excludes this signal, without consuming allowance."""
    def __init__(self, detail, *, terminal_state="", target=None):
        super().__init__(detail)
        self.terminal_state = terminal_state
        self.target = target


def open_target(target):
    if target.new_chat is not None:
        from .queued_chats import hydrate, snapshot
        phase = (snapshot(target.key) or {}).get("phase")
        if phase in {"queued", "creating"}:
            raise ValueError("This chat is queued or still being created; wait for its creation writer to close")
        target = hydrate(target)
        if target.kind == "new_chat":
            raise ValueError("This chat is queued and has not been created yet; enable monitoring and wait for quota")
    if target.kind == "session":
        from .session_delivery import open_session
        return open_session(target)
    if target.kind != "thread" or not target.deeplink:
        raise ValueError("This target has no chat link")
    if sys.platform == "win32":
        os.startfile(target.deeplink)
    else:
        subprocess.run(["xdg-open", target.deeplink], check=True, timeout=CODEX_IPC_TIMEOUTS.admission,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _owner_for_delivery(desktop, target):
    try:
        return desktop.owner(target.id)
    except RuntimeError as exc:
        if str(exc) != "no-client-found":
            raise
    # Open only this explicitly selected chat; its native owner handles loading.
    open_target(target)
    deadline = time.monotonic() + CODEX_IPC_TIMEOUTS.admission
    while True:
        try:
            return desktop.owner(target.id)
        except RuntimeError as exc:
            if str(exc) != "no-client-found" or time.monotonic() >= deadline:
                raise ProviderUnavailable("Chat did not become available in the desktop") from exc
            time.sleep(.3)


@contextmanager
def _desktop_connection(target):
    """Only definite pre-connection failures may trigger an optional launch."""
    endpoint = target.endpoint
    if not endpoint:
        if not target.instance or sys.platform != "linux":
            raise ProviderUnavailable("Codex desktop connection unavailable. Open the desktop app for this profile, then refresh targets")
        from .desktop_router import ensure_router
        endpoint = ensure_router(target)
    desktop = DesktopIPC(endpoint, timeout=CODEX_IPC_TIMEOUTS.connection)
    try:
        connection = desktop.__enter__()
    except RuntimeError as exc:
        if (sys.platform != "linux" or not target.instance or
                not isinstance(exc.__cause__, (FileNotFoundError, ConnectionRefusedError))):
            raise
        from .desktop_router import ensure_router
        endpoint = ensure_router(target)
        desktop = DesktopIPC(endpoint, timeout=CODEX_IPC_TIMEOUTS.connection)
        connection = desktop.__enter__()
    try:
        yield connection
    finally:
        desktop.__exit__(None, None, None)


def _send_thread(target, text, *, manual=False, initial_goal=False):
    if target.provider != "codex":
        raise UnsupportedCapability(f"{target.provider.title()} targets do not support Codex thread delivery")
    with _desktop_connection(target) as desktop:
        owner = _owner_for_delivery(desktop, target)
        from .delivery_status import load_status, log_decision, with_snapshot
        source = "manual" if manual else "automatic"
        owner, snapshot = load_status(desktop, target, owner, open_chat=open_target,
                                      find_owner=desktop.owner, source=source)
        target = with_snapshot(target, snapshot)
        task = snapshot["task"]
        raw_goal = snapshot.get("goal")
        goal_state = parse_task_status(raw_goal) if raw_goal is not None else None
        protected = not manual and goal_state in GOAL_PROTECTED_STATUSES
        paused = not manual and not initial_goal and goal_state == TaskStatus.PAUSED
        running = not manual and not initial_goal and not task_allowed(task["type"])
        if protected or paused or running:
            reason = "skip automatic message: " + (f"Goal is {raw_goal}" if protected or paused else "task is already running/waiting")
            log_decision(target, snapshot, reason, source=source, status="skipped")
            raise DeliverySkipped(reason, terminal_state="complete" if goal_state == TaskStatus.COMPLETED else "", target=target)
        task_state = parse_task_status(task.get("type")) if isinstance(task, dict) else TaskStatus.UNAVAILABLE
        is_active_task = task_state in {TaskStatus.ACTIVE, TaskStatus.RUNNING}
        log_decision(target, snapshot, "steer the active turn" if is_active_task else "send the message", source=source)
        try:
            if is_active_task:
                desktop.steer(target.id, text, owner)
            else:
                desktop.send(target.id, text, owner)
        except (DeliveryUncertain, RechargeError, OSError, ValueError, RuntimeError) as exc:
            try:
                exc.target = target
            except (AttributeError, TypeError):
                pass
            raise
        return target


ANTIGRAVITY_GOAL_RESUME_PROMPT = "Continue working on the active goal until it is complete."


def _call_continue_session(target, message, *, manual=False, enter_presses=1, key_delay=0.12):
    from .session_delivery import continue_session
    if getattr(continue_session, "__module__", "") == "recharge_ai_task.session_delivery":
        return continue_session(target, message, manual=manual,
                                enter_presses=enter_presses, key_delay=key_delay)
    return continue_session(target, message)


def _recover_antigravity_session(target, text, *, manual=False, send_prompt=True, require_goal=False,
                                 enter_presses=1, key_delay=.12, actions=None):
    """Resume an unfinished Antigravity /goal using verified live SQLite conversation state."""
    from .session_catalog import validate_session

    def perform(action, operation):
        return operation() if actions is None else actions.perform(action, operation)

    try:
        refreshed = validate_session(target)
        fresh = target.with_snapshot(
            replace(
                refreshed.snapshot,
                identity=replace(refreshed.identity, tracking_key=target.tracking_key),
                new_chat=target.new_chat,
            ),
        )
        if actions is not None:
            actions.target = fresh
        if send_prompt and not text.strip():
            raise ValueError("Signal text cannot be empty")
        goal_state = parse_task_status(fresh.goal_status)
        task_state = parse_task_status(fresh.task_status)
        if goal_state == TaskStatus.COMPLETED:
            detail = "Skipped — goal is complete"
            return DeliveryResult(
                fresh, True, detail, skipped=True, terminal_state="complete",
                action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
            )
        if goal_state == TaskStatus.NO_GOAL and require_goal:
            detail = "Skipped — chat has no goal"
            return DeliveryResult(
                fresh, True, detail, skipped=True,
                action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
            )
        if goal_state == TaskStatus.UNAVAILABLE:
            raise ProviderUnavailable("Current Antigravity goal status is unavailable; no signal sent")
        if goal_state == TaskStatus.PAUSED and not manual:
            detail = "Skipped — goal is paused"
            return DeliveryResult(
                fresh, True, detail, skipped=True,
                action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
            )
        if task_state in {TaskStatus.RUNNING, TaskStatus.STOPPING} and not manual:
            detail = "Skipped — task is already running"
            return DeliveryResult(
                fresh, True, detail, skipped=True,
                action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
            )
        if goal_state == TaskStatus.ACTIVE:
            if not send_prompt:
                detail = "Goal already active — no activation sent"
                return DeliveryResult(
                    fresh, True, detail, skipped=True,
                    action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
                )
            detail = perform("prompt", lambda: _call_continue_session(
                fresh, actions.message if actions is not None else text,
                manual=manual, enter_presses=enter_presses, key_delay=key_delay))
            if actions is not None:
                actions.confirm_goal()
            return DeliveryResult(
                fresh, True, f"Goal already active; {detail}",
                action_outcomes=(
                    ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, "Goal already active"),
                    ActionOutcome("prompt", DeliveryOutcome.ACCEPTED, detail),
                ),
            )
        if goal_state in {TaskStatus.STOPPED_BY_QUOTA, TaskStatus.ERROR, TaskStatus.PAUSED}:
            if send_prompt:
                # Continuing an Antigravity chat with an unfinished /goal re-enters its
                # active goal_accumulator loop in the same turn, avoiding duplicate turns.
                detail = perform("prompt", lambda: _call_continue_session(
                    fresh, actions.message if actions is not None else text,
                    manual=manual, enter_presses=enter_presses, key_delay=key_delay))
                if actions is not None:
                    perform("goal", lambda: "Antigravity goal resumed with continuation message")
                    actions.confirm_goal()
                return DeliveryResult(
                    fresh, True, f"Antigravity goal resumed; {detail}",
                    action_outcomes=(
                        ActionOutcome("goal", DeliveryOutcome.ACCEPTED, "Antigravity goal resumed"),
                        ActionOutcome("prompt", DeliveryOutcome.ACCEPTED, detail),
                    ),
                )
            detail = perform("goal", lambda: _call_continue_session(
                fresh, ANTIGRAVITY_GOAL_RESUME_PROMPT,
                manual=manual, enter_presses=enter_presses, key_delay=key_delay))
            if actions is not None:
                actions.confirm_goal()
            return DeliveryResult(
                fresh, True, f"Antigravity goal resumed; {detail}",
                action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ACCEPTED, detail),),
            )
        detail = f"Skipped — goal is {fresh.goal_status}"
        return DeliveryResult(
            fresh, True, detail, skipped=True,
            action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
        )
    except DeliverySkipped as exc:
        return DeliveryResult(exc.target or target, True, "Skipped — live status: " + str(exc), skipped=True, terminal_state=exc.terminal_state)
    except DeliveryUncertain as exc:
        return DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.UNCERTAIN)
    except LimitReached as exc:
        return DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.PERMANENTLY_REJECTED)
    except RechargeError as exc:
        unconfirmed = (actions is not None and "goal" not in actions.completed
                       and actions.outcomes.get("goal") in {"accepted", "uncertain"})
        outcome = DeliveryOutcome.UNCERTAIN if unconfirmed else classify_execution_error(exc)
        return DeliveryResult(target, detail=str(exc), outcome=outcome)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        unconfirmed = (actions is not None and "goal" not in actions.completed
                       and actions.outcomes.get("goal") in {"accepted", "uncertain"})
        outcome = DeliveryOutcome.UNCERTAIN if unconfirmed else DeliveryOutcome.TEMPORARILY_WITHHELD
        return DeliveryResult(target, detail=str(exc), outcome=outcome)


def recover_target(target, text, *, manual=False, send_prompt=True, require_goal=False, enter_presses=1, key_delay=.12, actions=None, expected_goal=None):
    """Activate quota-stopped goals, then continue in the desktop owner.

    Explicit manual recovery may also resume paused goals. Automatic recovery
    respects pauses. Window identities cannot identify an individual goal.
    """
    if target.provider == "antigravity" and target.kind == "session":
        return _recover_antigravity_session(
            target, text, manual=manual, send_prompt=send_prompt, require_goal=require_goal,
            enter_presses=enter_presses, key_delay=key_delay, actions=actions,
        )
    if target.kind != "thread" or target.provider != "codex":
        return DeliveryResult(target, False,
            "Native goal recovery requires a chat ID; select a chat or turn off Goal for this target", retryable=False)
    from .goal_control import NativeGoals, GOAL_IDENTITY_FIELDS
    def reconcile_goal_snapshot(snapshot, expected):
        """Keep a stale owner null from hiding a matching persisted active Goal."""
        if (not isinstance(snapshot, dict) or snapshot.get("goal") is not None
                or not snapshot.get("goal_available", "goal" in snapshot)):
            return snapshot
        current = goals.get(target.id)
        if (current is None or any(current.get(field) != expected.get(field) for field in GOAL_IDENTITY_FIELDS)
                or not activation_verified(current.get("status"))):
            return snapshot
        reconciled = dict(snapshot)
        # Preserve goal_current from the owner snapshot. The persisted row proves
        # the Goal exists; it does not prove that the owner has hydrated it.
        reconciled.update(goal=current["status"], goal_available=True, goal_source="persisted")
        return reconciled
    def perform(action, operation):
        return operation() if actions is None else actions.perform(action, operation)
    try:
        if not target.instance or target.endpoint and Path(target.endpoint).resolve() != (Path(target.instance) / "ipc/ipc.sock").resolve():
            raise ProfileMismatch("Desktop endpoint does not match the selected Codex profile")
        if send_prompt and not text.strip():
            raise DefinitiveRejection("Signal text cannot be empty", retryable=True)
        with NativeGoals(target.instance) as goals:
            goal = goals.get(target.id)
            if expected_goal is not None and (goal is None or any(
                    goal.get(field) != expected_goal.get(field) for field in GOAL_IDENTITY_FIELDS)):
                return DeliveryResult(target, detail="Goal changed before scheduled recovery", outcome=DeliveryOutcome.TEMPORARILY_WITHHELD)
            with _desktop_connection(target) as desktop:
                owner = _owner_for_delivery(desktop, target)
                from .delivery_status import load_status, log_decision, with_snapshot
                source = actions.source if actions is not None else "manual" if manual else "automatic"
                owner, snapshot = load_status(desktop, target, owner, open_chat=open_target,
                                              find_owner=desktop.owner, source=source)
                if goal is not None:
                    snapshot = reconcile_goal_snapshot(snapshot, goal)
                target = with_snapshot(target, snapshot)
                if actions is not None:
                    actions.target = target
                log_decision(target, snapshot, "evaluate native Goal recovery using verified live status", source=source)
                snapshot_goal = parse_task_status(snapshot.get("goal")) if snapshot.get("goal") is not None else None
                saved_goal = parse_task_status(goal.get("status")) if goal is not None else None
                stale_completed = (
                    snapshot_goal == TaskStatus.COMPLETED
                    and snapshot.get("goal_current") is False
                    and goal is not None
                    and saved_goal != TaskStatus.COMPLETED
                )
                if snapshot_goal == TaskStatus.COMPLETED and not stale_completed:
                    log_decision(target, snapshot, "skip Goal: work is complete", source=source, status="skipped")
                    return DeliveryResult(target, True, "Skipped — goal is complete", skipped=True, terminal_state="complete")
                if snapshot.get("goal") is not None and not stale_completed and not goal_allowed(snapshot["goal"], manual=manual):
                    log_decision(target, snapshot, "skip Goal: live Goal is protected or intentionally paused", source=source, status="skipped")
                    return DeliveryResult(target, True, f"Skipped — live goal is {snapshot['goal']}", skipped=True)
                if require_goal and goal is None:
                    log_decision(target, snapshot, "skip Goal: chat has no goal", source=source, status="skipped")
                    return DeliveryResult(target, True, "Skipped — chat has no goal", skipped=True)
                if goal is not None and not goal_allowed(goal["status"], manual=manual):
                    log_decision(target, snapshot, f"skip Goal: saved Goal is {goal['status']}", source=source, status="skipped")
                    return DeliveryResult(target, True, f"Skipped — goal is {goal['status']}", skipped=True)
                task = snapshot.get("task")
                if not isinstance(task, dict) or not valid_status(task.get("type")):
                    raise ProviderUnavailable("Current task status is unavailable; no signal sent")
                if not task_allowed(task["type"], manual=manual):
                    log_decision(target, snapshot, "skip Goal: task is running or waiting for input", source=source, status="skipped")
                    return DeliveryResult(target, True, "Skipped — task is already running or waiting for input", skipped=True)
                if goal is None and snapshot_goal == TaskStatus.COMPLETED:
                    log_decision(target, snapshot, "skip Goal: work is complete", source=source, status="skipped")
                    return DeliveryResult(target, True, "Skipped — goal is complete", skipped=True)
                resumed = False
                if not manual and snapshot_goal == TaskStatus.PAUSED:
                    log_decision(target, snapshot, "skip Goal: intentional pause", source=source, status="skipped")
                    return DeliveryResult(target, True, "Skipped — desktop goal is paused", skipped=True)
                if goal is not None and (saved_goal != TaskStatus.ACTIVE
                        or manual and snapshot_goal in {TaskStatus.PAUSED, TaskStatus.STOPPED_BY_QUOTA}):
                    resumed = goals.resume(target.id, goal, allow_paused=manual, allow_active=manual,
                        activate=lambda: perform("goal", lambda: desktop.resume_goal(target, goal)))
                    if not resumed:
                        log_decision(target, snapshot, "skip Goal: goal changed before recovery", source=source, status="skipped")
                        return DeliveryResult(target, True, "Skipped — goal changed before recovery", skipped=True)
                else:
                    # Respect a pause or replacement that occurred during the
                    # owner/status lookup even when this began as a normal send.
                    fresh = goals.get(target.id)
                    if fresh is not None and not goal_allowed(fresh["status"], manual=manual):
                        log_decision(target, snapshot, f"skip Goal: goal became {fresh['status']}", source=source, status="skipped")
                        return DeliveryResult(target, True, f"Skipped — goal is {fresh['status']}", skipped=True)
                    if goal is None and fresh is not None:
                        log_decision(target, snapshot, "skip Goal: new goal appeared before recovery", source=source, status="skipped")
                        return DeliveryResult(target, True, "Skipped — a new goal appeared before recovery", skipped=True)
                    if goal is not None and (fresh is None or any(
                            fresh.get(k) != goal.get(k) for k in GOAL_IDENTITY_FIELDS)):
                        log_decision(target, snapshot, "skip Goal: goal changed before recovery", source=source, status="skipped")
                        return DeliveryResult(target, True, "Skipped — goal changed before recovery", skipped=True)
                if goal is not None:
                    owner, snapshot = load_status(desktop, target, owner, open_chat=open_target,
                                                  find_owner=desktop.owner, source=source)
                    if goal is not None:
                        snapshot = reconcile_goal_snapshot(snapshot, goal)
                    target = with_snapshot(target, snapshot)
                    if actions is not None:
                        actions.target = target
                    if parse_task_status(snapshot.get("goal")) == TaskStatus.COMPLETED:
                        if actions is not None:
                            actions.confirm_goal()
                        detail = "Goal completed during recovery; no further automatic message sent"
                        log_decision(target, snapshot, "Goal completed during recovery; do not send another automatic message", source=source, status="skipped")
                        return DeliveryResult(
                            target, True, detail, terminal_state="complete",
                            action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
                        )
                    if not activation_verified(snapshot.get("goal")):
                        raise DeliveryUncertain("Native Goal activation was not visible in the desktop; no prompt sent")
                    task = snapshot.get("task")
                    if not isinstance(task, dict) or not valid_status(task.get("type")):
                        raise DeliveryUncertain("Native Goal was activated, but its task state could not be verified; no prompt sent")
                if goal is not None and actions is not None:
                    actions.confirm_goal()
                is_active_task = parse_task_status(task["type"]) in {TaskStatus.ACTIVE, TaskStatus.RUNNING}
                if send_prompt:
                    log_decision(target, snapshot, "send message after native Goal verification", source=source, action="decision")
                    if goal is not None and is_active_task:
                        perform("prompt", lambda: desktop.steer(target.id, actions.message if actions is not None else text, owner))
                    else:
                        perform("prompt", lambda: desktop.send(target.id, actions.message if actions is not None else text, owner))
                if goal is not None:
                    try:
                        after = goals.get(target.id)
                        if after is None or not activation_verified(after["status"]):
                            raise ValueError("Goal did not remain active after continuation")
                        if any(after.get(k) != goal.get(k) for k in GOAL_IDENTITY_FIELDS):
                            raise ValueError("Goal changed after continuation")
                    except Exception as exc:
                        raise DeliveryUncertain("Continuation accepted, but the resulting goal state was not confirmed; check this chat") from exc
                if not send_prompt:
                    if not resumed:
                        detail = "Goal already active — no activation sent"
                        log_decision(target, snapshot, "skip Goal: already active, no activation sent", source=source, status="skipped")
                        return DeliveryResult(
                            target, True, detail, skipped=True,
                            action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),),
                        )
                    detail = (
                        "Native goal activation verified; current turn continues, no prompt sent" if is_active_task else
                        "Native goal activation verified in the desktop; no prompt sent"
                    )
                    return DeliveryResult(
                        target, True, detail,
                        action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ACCEPTED, detail),),
                    )
                if goal is None:
                    detail = "No goal; continuation accepted"
                    action_outcomes = (ActionOutcome("prompt", DeliveryOutcome.ACCEPTED, detail),)
                elif resumed:
                    detail = "Native goal activation verified; continuation accepted"
                    action_outcomes = (
                        ActionOutcome("goal", DeliveryOutcome.ACCEPTED, "Native goal activation verified"),
                        ActionOutcome("prompt", DeliveryOutcome.ACCEPTED, "continuation accepted"),
                    )
                else:
                    detail = "Goal already active; continuation accepted"
                    action_outcomes = (
                        ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, "Goal already active"),
                        ActionOutcome("prompt", DeliveryOutcome.ACCEPTED, "continuation accepted"),
                    )
                return DeliveryResult(target, True, detail, action_outcomes=action_outcomes)
    except DeliveryUncertain as exc:
        return DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.UNCERTAIN)
    except LimitReached as exc:
        return DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.PERMANENTLY_REJECTED)
    except RechargeError as exc:
        unconfirmed = (actions is not None and "goal" not in actions.completed
                       and actions.outcomes.get("goal") in {"accepted", "uncertain"})
        outcome = DeliveryOutcome.UNCERTAIN if unconfirmed else classify_execution_error(exc)
        return DeliveryResult(target, detail=str(exc), outcome=outcome)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        unconfirmed = (actions is not None and "goal" not in actions.completed
                       and actions.outcomes.get("goal") in {"accepted", "uncertain"})
        outcome = DeliveryOutcome.UNCERTAIN if unconfirmed else DeliveryOutcome.TEMPORARILY_WITHHELD
        return DeliveryResult(target, detail=str(exc), outcome=outcome)


def _codex_send_shortcut(profile=""):
    """Read Codex's composer.submit keybinding ('modEnter', 'enter', or '')."""
    import json
    from .targets import codex_home
    base = Path(profile).expanduser() if profile else codex_home()
    path = base / "keybindings.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(entries, list):
        return ""
    found = ""
    for item in entries:
        if not isinstance(item, dict) or item.get("command") != "composer.submit":
            continue
        raw = item.get("key")
        if not isinstance(raw, str):
            found = ""
            continue
        cleaned = raw.strip().lower().replace(" ", "")
        if cleaned in {"cmdorctrl+enter", "ctrl+enter", "control+enter", "mod+enter",
                       "cmd+enter", "meta+enter", "cmdorctrl+return", "ctrl+return"}:
            found = "modEnter"
        elif cleaned in {"enter", "return"}:
            found = "enter"
    return found


def _window_submit_shortcut(target):
    if target.provider == "antigravity":
        from .antigravity import antigravity_send_shortcut
        return antigravity_send_shortcut()
    if target.provider == "codex":
        return _codex_send_shortcut(target.instance if target.kind == "thread" else "")
    return ""


def _press_window_submit(target, shortcut, enter_presses, key_delay, *, check_focus=None):
    if sys.platform == "win32":
        import ctypes
        user32 = ctypes.windll.user32
        for _ in range(max(1, enter_presses)):
            if check_focus is not None:
                check_focus()
            if shortcut == "modEnter":
                user32.keybd_event(0x11, 0, 0, 0)
                user32.keybd_event(0x0D, 0, 0, 0)
                user32.keybd_event(0x0D, 0, 2, 0)
                user32.keybd_event(0x11, 0, 2, 0)
            else:
                user32.keybd_event(0x0D, 0, 0, 0)
                user32.keybd_event(0x0D, 0, 2, 0)
            time.sleep(key_delay)
        return
    for _ in range(max(1, enter_presses)):
        if check_focus is not None:
            check_focus()
        if shortcut == "modEnter":
            # `xdotool key ctrl+Return` releases Control_L before Return in forward
            # order within ~12ms, which Electron/Chromium composers can drop.
            # Hold Control_L explicitly across Return press/release (LIFO order).
            subprocess.run(["xdotool", "keydown", "--clearmodifiers", "Control_L"], check=True, timeout=CODEX_IPC_TIMEOUTS.shutdown)
            try:
                if key_delay > 0:
                    time.sleep(min(0.06, key_delay))
                subprocess.run(["xdotool", "key", "--delay", "40", "Return"], check=True, timeout=CODEX_IPC_TIMEOUTS.shutdown)
                if key_delay > 0:
                    time.sleep(min(0.06, key_delay))
            finally:
                subprocess.run(["xdotool", "keyup", "Control_L"], check=False, timeout=CODEX_IPC_TIMEOUTS.shutdown)
        else:
            subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], check=True, timeout=CODEX_IPC_TIMEOUTS.shutdown)
        time.sleep(key_delay)


def _send_window(target, text, enter_presses, key_delay, *, submit_shortcut=None):
    if target.instance.startswith("atspi:"):
        from .wayland_input import send_window
        return send_window(target, text)
    from .display_session import is_wayland
    if is_wayland():
        windows = discover_windows(target.provider, x11=True)
    else:
        windows = discover_windows() if target.provider == "codex" else discover_windows(target.provider)
    current = {w.key: w for w in windows}.get(target.key)
    if target.pid is None or current is None or current.pid != target.pid:
        raise ProviderUnavailable("Selected window closed or its ID was reused; refresh targets")
    if target.provider == "antigravity" and current.title != target.title:
        raise ProviderUnavailable("The selected Antigravity window changed chats; refresh targets")
    shortcut = _window_submit_shortcut(target) if submit_shortcut is None else submit_shortcut
    if sys.platform == "win32":
        import ctypes
        from .desktop_input import _win_paste_text
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = int(target.id)
        user32.SetForegroundWindow(hwnd)
        time.sleep(.2)
        if user32.GetForegroundWindow() != hwnd:
            raise ProviderUnavailable("Selected AI window could not be activated")
        _win_paste_text(text)
        def check_win_focus():
            if user32.GetForegroundWindow() != hwnd:
                raise SessionBusy("Focus changed before sending")
        _press_window_submit(target, shortcut, enter_presses, key_delay, check_focus=check_win_focus)
    else:
        subprocess.run(["xdotool", "windowactivate", "--sync", target.id], check=True, timeout=CODEX_IPC_TIMEOUTS.connection)
        def check_focus():
            active = subprocess.check_output(["xdotool", "getactivewindow"], text=True, timeout=CODEX_IPC_TIMEOUTS.shutdown).strip()
            if active != target.id:
                raise SessionBusy("Focus moved away from the selected AI window")
        check_focus()
        if target.provider == "antigravity":
            from .wayland_input import NativeComposerUnavailable, verify_focused_composer
            try:
                verify_focused_composer(current, focus_if_needed=True)
            except NativeComposerUnavailable:
                raise
            except Exception as exc:
                raise ProviderUnavailable(f"Cannot verify the focused empty Antigravity composer: {exc}") from exc
        try:
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "5", "--", text], check=True, timeout=CODEX_IPC_TIMEOUTS.completion)
            if key_delay > 0:
                time.sleep(max(key_delay, 0.25))
            if target.provider == "antigravity":
                try:
                    verify_focused_composer(current, expected_text=text)
                except Exception as exc:
                    raise DeliveryUncertain(f"Cannot verify the Antigravity composer after entering text: {exc}") from exc
            _press_window_submit(target, shortcut, enter_presses, key_delay, check_focus=check_focus)
        except (OSError, subprocess.SubprocessError, SessionBusy, RuntimeError) as exc:
            raise DeliveryUncertain("Window input may have been entered; check its composer before retrying manually") from exc


def deliver_targets(targets, text, *, enter_presses=1, key_delay=.12, manual=False, initial_goal=False):
    if not text.strip():
        raise ValueError("Signal text cannot be empty")
    results = []
    seen = set()
    for target in targets:
        if target.key in seen:
            continue
        seen.add(target.key)
        try:
            live_target = target
            if target.kind == "thread":
                if manual or initial_goal:
                    updated = _send_thread(target, text, manual=manual, initial_goal=initial_goal)
                else:
                    updated = _send_thread(target, text)
                if isinstance(updated, Target):
                    live_target = updated
            elif target.kind == "session":
                detail = _call_continue_session(target, text, manual=manual,
                                                enter_presses=enter_presses, key_delay=key_delay)
                if target.provider == "antigravity":
                    try:
                        from .session_catalog import validate_session
                        refreshed = validate_session(target)
                        live_target = target.with_snapshot(
                            replace(
                                refreshed.snapshot,
                                identity=replace(refreshed.identity, tracking_key=target.tracking_key),
                                new_chat=target.new_chat,
                            ),
                        )
                    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                        _log.debug("Could not refresh Antigravity session %s after delivery: %s", target.id, exc)
                result = DeliveryResult(live_target, True, detail)
            elif target.kind == "window":
                if target.provider == "antigravity":
                    from .session_delivery import deliver_antigravity_window
                    detail = deliver_antigravity_window(target, text, enter_presses=enter_presses, key_delay=key_delay)
                    result = DeliveryResult(live_target, True, detail)
                else:
                    _send_window(target, text, enter_presses, key_delay)
                    result = DeliveryResult(live_target, True, "Signal accepted")
            else:
                raise UnsupportedCapability(f"Unsupported target kind: {target.kind}")
            if target.kind == "thread":
                result = DeliveryResult(live_target, True, "Signal accepted")
        except DeliverySkipped as exc:
            result = DeliveryResult(exc.target or target, True, "Skipped — live status: " + str(exc), skipped=True, terminal_state=exc.terminal_state)
        except DeliveryUncertain as exc:
            result = DeliveryResult(getattr(exc, "target", None) or target,
                                    detail=user_facing_uncertain_detail(str(exc)), outcome=DeliveryOutcome.UNCERTAIN)
        except RechargeError as exc:
            result = DeliveryResult(getattr(exc, "target", None) or target, detail=str(exc), outcome=classify_execution_error(exc))
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
            result = DeliveryResult(getattr(exc, "target", None) or target, detail=str(exc), outcome=DeliveryOutcome.TEMPORARILY_WITHHELD)
        from .delivery_status import status_summary
        _log.info("target=%s %s success=%s detail=%s [%s]", result.target.id, target_label(result.target), result.success, result.detail, status_summary(result.target))
        results.append(result)
    return results


def send_signals(targets, text, *, manual=False, enter_presses=1, key_delay=.12, initial_goal=False, recovery_cycle="", expected_goals=None):
    """Honor each target's actions, overrides and persistent allowances."""
    from .config import AppConfig
    from .activity import record
    from .delivery_status import append_status
    source = "manual" if manual else "automatic"
    results, seen = [], set()
    try:
        config, ledger = AppConfig.load(), UsageLedger()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        for target in targets:
            record(target, source, "signals", "failed", append_status(f"Cannot read delivery allowances: {exc}", target))
        return [DeliveryResult(t, detail=f"Cannot read delivery allowances: {exc}", outcome=DeliveryOutcome.PERMANENTLY_REJECTED) for t in targets]
    for target in targets:
        if target.key in seen:
            continue
        seen.add(target.key)
        if target.new_chat is not None:
            from .queued_chats import snapshot
            queued = snapshot(target.key)
            if not queued or queued["phase"] != "started":
                detail = "New chats start only through monitoring after quota verification"
                record(target, source, "signals", "skipped", append_status(detail, target))
                results.append(DeliveryResult(target, True, detail, skipped=True))
                continue
        prompt, goal = target.signal_actions()
        message = effective_message(target, text)
        budget = None
        try:
            budget = ActionBudget(ledger, target, config, source=source, message=message, default_message=text, recovery_cycle=recovery_cycle)
            withheld = prompt and not budget.available("prompt")
            if withheld:
                prompt = False
            if not prompt and not goal:
                detail = "Skipped — message limit reached" if withheld else "Skipped — no signals selected"
                prompt_outcomes = (ActionOutcome("prompt", DeliveryOutcome.ALREADY_SATISFIED, detail),) if withheld else ()
                result = DeliveryResult(target, detail=detail, outcome=DeliveryOutcome.ALREADY_SATISFIED,
                                        action_outcomes=prompt_outcomes)
            elif goal and not budget.available("goal"):
                detail = "Skipped — Goal limit reached"
                result = DeliveryResult(target, detail=detail, outcome=DeliveryOutcome.ALREADY_SATISFIED,
                                        action_outcomes=(ActionOutcome("goal", DeliveryOutcome.ALREADY_SATISFIED, detail),))
            elif prompt and not message.strip():
                detail = "Prompt message cannot be empty"
                result = DeliveryResult(target, detail=detail, outcome=DeliveryOutcome.TEMPORARILY_WITHHELD,
                                        action_outcomes=(ActionOutcome("prompt", DeliveryOutcome.TEMPORARILY_WITHHELD, detail),))
            elif goal:
                try:
                    result = recover_target(target, message, manual=manual or initial_goal, send_prompt=prompt,
                        require_goal=True, enter_presses=enter_presses, key_delay=key_delay, actions=budget,
                        expected_goal=(expected_goals or {}).get(target.key))
                except DeliveryUncertain as exc:
                    result = DeliveryResult(target, detail=user_facing_uncertain_detail(str(exc)), outcome=DeliveryOutcome.UNCERTAIN)
                except RechargeError as exc:
                    result = DeliveryResult(target, detail=str(exc), outcome=classify_execution_error(exc))
                except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    result = DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.TEMPORARILY_WITHHELD)
                if not result.action_outcomes and "prompt" not in budget.attempted:
                    result = replace(result, action_outcomes=(ActionOutcome("goal", result.outcome, result.detail),))
                # Save Goal uncertainty before the independent message attempt.
                # A later message rejection must not change its own allowance to uncertain.
                if result.outcome == DeliveryOutcome.UNCERTAIN and "goal" in budget.attempted - budget.completed:
                    budget.mark_uncertain("goal", result.detail)
            else:
                result = budget.perform("prompt", lambda: deliver_targets([target], budget.message,
                    enter_presses=enter_presses, key_delay=key_delay, manual=manual, initial_goal=initial_goal)[0])
                if not result.action_outcomes:
                    result = replace(result, action_outcomes=(ActionOutcome("prompt", result.outcome, result.detail),))
            if goal and prompt and "prompt" not in budget.attempted:
                # Goal handling has finished, including skips, failures and unknown
                # acknowledgements. Never repeat a message already attempted there.
                current_target = result.target
                try:
                    sent = budget.perform("prompt", lambda: deliver_targets([current_target], budget.message,
                        enter_presses=enter_presses, key_delay=key_delay, manual=manual, initial_goal=initial_goal)[0])
                    accepted_at = time.time() if sent.outcome == DeliveryOutcome.ACCEPTED else None
                except DeliveryUncertain as exc:
                    accepted_at = None
                    sent = DeliveryResult(current_target, detail=user_facing_uncertain_detail(str(exc)), outcome=DeliveryOutcome.UNCERTAIN)
                except EmptyMessageDraft as exc:
                    accepted_at = None
                    sent = DeliveryResult(current_target, detail=str(exc), outcome=DeliveryOutcome.TEMPORARILY_WITHHELD)
                except RechargeError as exc:
                    accepted_at = None
                    sent = DeliveryResult(current_target, detail=str(exc), outcome=classify_execution_error(exc))
                except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    accepted_at = None
                    sent = DeliveryResult(current_target, detail=str(exc), outcome=DeliveryOutcome.PERMANENTLY_REJECTED)
                goal_outcomes = result.action_outcomes or (ActionOutcome("goal", result.outcome, result.detail),)
                prompt_outcomes = sent.action_outcomes or (ActionOutcome("prompt", sent.outcome, sent.detail),)
                result = DeliveryResult(
                    sent.target,
                    result.success and sent.success,
                    f"Goal: {result.detail}; Message: {sent.detail}",
                    result.retryable and sent.retryable,
                    result.skipped and sent.skipped,
                    uncertain=result.uncertain or sent.uncertain,
                    terminal_state=sent.terminal_state or result.terminal_state,
                    action_outcomes=goal_outcomes + prompt_outcomes,
                    prompt_accepted_at=accepted_at,
                )
            if withheld:
                existing_outcomes = result.action_outcomes or ((ActionOutcome("goal", result.outcome, result.detail),) if goal else ())
                result = replace(
                    result,
                    detail=result.detail + "; message limit reached",
                    action_outcomes=existing_outcomes + (ActionOutcome("prompt", DeliveryOutcome.ALREADY_SATISFIED, "message limit reached"),),
                )
        except DeliveryUncertain as exc:
            result = DeliveryResult(target, detail=user_facing_uncertain_detail(str(exc)), outcome=DeliveryOutcome.UNCERTAIN)
        except EmptyMessageDraft as exc:
            result = DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.TEMPORARILY_WITHHELD)
        except RechargeError as exc:
            result = DeliveryResult(target, detail=str(exc), outcome=classify_execution_error(exc))
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
            result = DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.PERMANENTLY_REJECTED)
        reported_target = result.target
        if budget is not None:
            budget.target = reported_target
            result = replace(result, completed_actions=tuple(sorted(budget.completed)))
            if result.outcome == DeliveryOutcome.UNCERTAIN:
                for action in budget.attempted - budget.completed:
                    if budget.outcomes.get(action) not in {"uncertain", "failed", "skipped"}:
                        budget.mark_uncertain(action, result.detail)
            for action, enabled in (("goal", target.signal_actions()[1]), ("prompt", target.signal_actions()[0])):
                if enabled and action not in budget.attempted and action not in budget.completed:
                    record(reported_target, source, action, "skipped", append_status(result.detail, reported_target),
                           message if action == "prompt" else "")
        record(reported_target, source, "signals", _ACTIVITY_STATUS_BY_OUTCOME[result.outcome], append_status(result.detail, reported_target))
        results.append(result)
    return results
