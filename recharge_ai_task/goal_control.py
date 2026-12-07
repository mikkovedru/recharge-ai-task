"""Read persisted goals and verify activation in the original desktop owner."""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from .codex_ipc import DeliveryUncertain
from .activity import target_label
from .targets import AppServer

from .recovery_rules import GOAL_ERROR_STATUSES, goal_allowed, activation_verified, valid_status


class NativeGoals:
    """Use an existing same-user daemon sharing the selected Codex profile.

    Goal reads operate on shared persisted state even for unloaded threads.
    Recovery methods never start threads or override objectives or budgets.
    Explicit creation uses this connection in new_chat and projects instead.
    Activation uses the desktop owner, including its UI and continuation loop.
    """
    def __init__(self, home, *, experimental=False):
        if not home:
            raise RuntimeError("Native goal control needs a chat with a Codex profile")
        self.home = Path(home).resolve()
        self.server = None
        self.experimental = experimental

    def __enter__(self):
        if not sys.platform.startswith("linux"):
            raise RuntimeError("Native goal recovery currently supports Linux chat-ID targets")
        directory = Path(f"/tmp/codex-daemon-{os.getuid()}")
        for endpoint in sorted(directory.glob("*")):
            try:
                info = endpoint.stat()
                if info.st_uid != os.getuid() or not stat.S_ISSOCK(info.st_mode):
                    continue
                server = AppServer(str(endpoint), **({"experimental": True} if self.experimental else {}))
                server.__enter__()
            except Exception:
                continue
            if server.home.resolve() == self.home:
                self.server = server
                return self
            server.__exit__()
        raise RuntimeError("Codex shared daemon unavailable for this profile; open Codex or start its daemon and retry")

    def __exit__(self, *args):
        self.server.__exit__(*args)

    def get(self, thread_id):
        result = self.server.call("thread/goal/get", {"threadId": thread_id})
        if not isinstance(result, dict) or "goal" not in result:
            raise ValueError("Codex did not return a goal state")
        goal = result["goal"]
        if goal is not None and (not isinstance(goal, dict) or goal.get("threadId") != thread_id
                or not valid_status(goal.get("status"))):
            raise ValueError("Codex returned an invalid goal identity or status")
        return goal

    def resume(self, thread_id, expected, *, activate, allow_paused=False, allow_active=False):
        # Recheck after desktop owner discovery, which can take time. A goal
        # edited, cleared or replaced in the meantime is left alone. Only an
        # explicit manual action may resume a goal already observed as paused.
        current = self.get(thread_id)
        if (current is None or not goal_allowed(current.get("status"), manual=allow_paused)
                or current.get("status") == "active" and not allow_active
                or current.get("status") != expected.get("status")):
            return False
        identity = ("threadId", "objective", "createdAt", "tokenBudget")
        if any(current.get(k) != expected.get(k) for k in identity):
            return False
        # Only the desktop owner's native Resume goal control updates both its
        # backend dispatcher and cached UI. A separate daemon's setter does not.
        activate()
        try:
            verified = self.get(thread_id)
            if not isinstance(verified, dict) or not activation_verified(verified.get("status")):
                raise ValueError("Goal did not become active")
            if any(verified.get(k) != current.get(k) for k in identity):
                raise ValueError("Goal identity or budget changed")
            if any(not isinstance(verified.get(k), (int, float)) or verified[k] < current[k]
                   for k in ("tokensUsed", "timeUsedSeconds")):
                raise ValueError("Goal accounting decreased during resume")
        except Exception as exc:
            raise DeliveryUncertain("Native goal activation could not be verified; no prompt was sent") from exc
        return True


def quota_stopped_targets(targets, stop=None):
    """Find quota-stopped or errored startup goals; failed reads remain explicit."""
    from contextlib import ExitStack
    candidates, errors = set(), []
    with ExitStack() as stack:
        profiles = {}
        for target in targets:
            if stop is not None and stop.is_set():
                break
            if target.kind == "session" and target.provider == "antigravity":
                try:
                    from .session_catalog import validate_session
                    fresh = validate_session(target)
                    if fresh.goal_status in {"Stopped by quota", "Error"}:
                        candidates.add(target.key)
                except Exception as exc:
                    errors.append(f"{target_label(target)} [{target.id}]: goal recovery check failed: {exc}")
                continue
            if target.kind != "thread":
                continue
            try:
                if target.instance not in profiles:
                    try:
                        profiles[target.instance] = stack.enter_context(NativeGoals(target.instance))
                    except Exception as exc:
                        profiles[target.instance] = str(exc)
                profile = profiles[target.instance]
                if isinstance(profile, str):
                    raise RuntimeError(profile)
                goal = profile.get(target.id)
                if goal is not None and goal_allowed(goal["status"]) and goal["status"] != "active":
                    candidates.add(target.key)
            except Exception as exc:
                errors.append(f"{target_label(target)} [{target.id}]: goal recovery check failed: {exc}")
    return candidates, errors
