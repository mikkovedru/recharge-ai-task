from dataclasses import replace

import pytest

from recharge_ai_task import session_delivery
from recharge_ai_task.targets import Target


@pytest.mark.parametrize("provider", ["antigravity", "opencode"])
def test_continue_session_retains_policy_and_tracking_with_fresh_metadata(monkeypatch, provider):
    original = Target("session", "chat", "Old title", instance="profile", endpoint="old",
                      cwd="/old", status="Saved", task_status="Idle", provider=provider,
                      send_prompt=False, send_goal=True, custom_prompt="persistent",
                      custom_prompt_once="one-time", prompt_limit=3, goal_limit=4,
                      tracking_key="selected-key")
    fresh = replace(original, title="Fresh title", cwd="/new", status="Open",
                    send_prompt=None, send_goal=None, custom_prompt=None,
                    custom_prompt_once="", prompt_limit=None, goal_limit=None, tracking_key="")
    monkeypatch.setattr(session_delivery, "validate_session", lambda _target: fresh)
    captured = []
    def deliver(target, message, **kwargs):
        captured.append((target, message, kwargs))
        return "ok"
    if provider == "antigravity":
        monkeypatch.setattr(session_delivery, "is_antigravity_desktop_session", lambda _target: True)
        monkeypatch.setattr(session_delivery, "_deliver_antigravity_desktop", deliver)
    else:
        monkeypatch.setattr(session_delivery, "_continue_opencode", deliver)
    assert session_delivery.continue_session(original, "Continue", manual=True) == "ok"
    routed = captured[0][0]
    assert (routed.title, routed.cwd, routed.status) == ("Fresh title", "/new", "Open")
    assert routed.policy == original.policy
    assert routed.tracking_key == original.tracking_key
