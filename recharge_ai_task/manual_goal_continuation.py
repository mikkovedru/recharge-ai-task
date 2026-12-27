"""Short-lived Goal-only continuations for explicit Send now actions."""
from __future__ import annotations

import threading
import time

from .domain.outcomes import DeliveryOutcome
from .goal_control import GOAL_IDENTITY_FIELDS, NativeGoals
from .watch import (WatchConfig, WatchState, _goal_continuation_record,
                    _next_goal_continuation_at, run_due_goal_continuations)


def capture_goals(targets):
    """Capture identities before initial delivery; unreadable Goals cannot be retried."""
    fingerprints = {}
    for target in targets:
        if target.provider != "codex" or target.kind != "thread" or not target.send_goal or not target.send_prompt:
            continue
        try:
            with NativeGoals(target.instance) as goals:
                goal = goals.get(target.id)
            if goal is not None:
                fingerprints[target.key] = {field: goal.get(field) for field in GOAL_IDENTITY_FIELDS}
        except Exception:
            continue
    return fingerprints


class ManualGoalContinuations:
    """Cancellable, in-memory worker. It never stores or sends a Message."""
    def __init__(self, targets, fingerprints, results, live_targets, status=lambda _message: None):
        self._stop = threading.Event()
        self._targets = tuple(targets)
        self._live_targets = live_targets
        self._status = status
        self._state = WatchState()
        now = time.time()
        for result in results:
            target = result.target
            outcomes = {item.action: item.outcome for item in result.action_outcomes}
            if (target.key in fingerprints and outcomes.get("goal") == DeliveryOutcome.TEMPORARILY_WITHHELD
                    and outcomes.get("prompt") == DeliveryOutcome.ACCEPTED):
                self._state.goal_continuations[target.key] = _goal_continuation_record(
                    target.instance, fingerprints[target.key], result.prompt_accepted_at or now)

    def start(self):
        if self._state.goal_continuations:
            threading.Thread(target=self._run, daemon=True).start()
        return self

    def cancel(self):
        self._stop.set()

    def _run(self):
        config = WatchConfig(provider="codex")
        while not self._stop.is_set():
            due = _next_goal_continuation_at(self._state.goal_continuations)
            if due is None or self._stop.wait(max(0, due - time.time())):
                return
            try:
                live = tuple(self._live_targets())
            except Exception:
                # Cannot verify current selection; stop rather than send.
                return
            if self._stop.is_set():
                return
            run_due_goal_continuations(time.time(), self._state, config, live, self._status, lambda: None)
