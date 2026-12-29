from dataclasses import replace
from types import SimpleNamespace

import pytest

from recharge_ai_task import antigravity_navigation as navigation
from recharge_ai_task.domain.errors import ProviderUnavailable
from recharge_ai_task.targets import Target


CID = "f5352351-728e-4596-a469-b9526856ebce"
PROFILE = "/tmp/antigravity-profile"
WINDOW = Target("window", "123", "Antigravity", instance=":0:456", pid=456,
                provider="antigravity")
SESSION = Target("session", CID, "Chat title", provider="antigravity",
                 instance=f"{PROFILE}", endpoint=f"{PROFILE}/conversations/{CID}.db",
                 status="Saved")


def _identity_fixture(monkeypatch, tmp_path):
    from recharge_ai_task import antigravity, session_catalog, targets

    profile = tmp_path / "antigravity"
    profile.mkdir()
    (profile / "DevToolsActivePort").write_text("1234\n")
    monkeypatch.setattr(antigravity, "antigravity_app_home", lambda: profile)
    monkeypatch.setattr(antigravity, "antigravity_desktop_config_dir", lambda: profile)
    monkeypatch.setattr(session_catalog, "validate_session", lambda target: target)
    monkeypatch.setattr(targets, "discover_windows", lambda _provider: [WINDOW])
    monkeypatch.setattr(navigation.psutil, "Process", lambda _pid: SimpleNamespace(
        exe=lambda: "/opt/antigravity-app", uids=lambda: SimpleNamespace(real=navigation.os.getuid()),
        create_time=lambda: 10.0))
    monkeypatch.setattr(navigation.subprocess, "check_output", lambda *_args, **_kwargs: "456\n")
    monkeypatch.setattr(navigation, "_listener_is_owned", lambda *_args: True)
    return profile


def test_reveal_rejects_wrong_profile(monkeypatch, tmp_path):
    profile = _identity_fixture(monkeypatch, tmp_path)
    wrong_profile = replace(SESSION, instance="/tmp/other-profile")
    with pytest.raises(ProviderUnavailable, match="identity"):
        navigation._validate_identity(WINDOW, wrong_profile)


def test_reveal_rejects_wrong_conversation_database(monkeypatch, tmp_path):
    profile = _identity_fixture(monkeypatch, tmp_path)
    wrong_db = replace(SESSION, instance=str(profile), endpoint=str(profile / "other.db"))
    with pytest.raises(ProviderUnavailable, match="identity"):
        navigation._validate_identity(WINDOW, wrong_db)


class _Socket:
    def __init__(self, clicked):
        self.clicked = clicked
        self.calls = []
        self.pending = None

    def send(self, raw):
        request = __import__("json").loads(raw)
        self.calls.append(request)
        if request["method"] == "Input.dispatchMouseEvent" and request["params"]["type"] == "mouseReleased":
            self.clicked["value"] = True
        self.pending = __import__("json").dumps({"id": request["id"], "result": {}})

    def recv(self):
        value, self.pending = self.pending, None
        return value

    def close(self):
        pass


def _setup_reveal(monkeypatch, *, page_count=1, initial_composer=False, row=None,
                  focused=True, active_results=None):
    clicked = {"value": False}
    socket_instances = []
    monkeypatch.setattr(navigation, "_validate_identity",
                        lambda _window, _target, expected_start=None: (SESSION, 10.0, 1234, WINDOW))
    monkeypatch.setattr(navigation.subprocess, "run", lambda *_args, **_kwargs: None)
    states = iter(active_results if active_results is not None else [focused, True, True, True])
    monkeypatch.setattr(navigation, "_active_window", lambda _window_id: next(states, True))
    pages = [({"id": f"P{i}"}, f"ws://127.0.0.1:1234/devtools/page/P{i}") for i in range(page_count)]
    monkeypatch.setattr(navigation, "_open_pages", lambda *_args: pages)

    def composer(_address, _cid, _timeout):
        if initial_composer and not clicked["value"]:
            return {"valid": True, "pageFocused": True}
        return {"valid": clicked["value"], "pageFocused": clicked["value"]}

    monkeypatch.setattr(navigation, "_composer_state", composer)
    anchor = row or {"focused": True, "visible": True, "count": 1,
                     "links": [{"x": 100, "y": 200, "hitMatches": True,
                                "visible": True, "focused": True}]}
    monkeypatch.setattr(navigation, "_anchor_state", lambda *_args: anchor)

    def connect(*_args, **_kwargs):
        sock = _Socket(clicked)
        socket_instances.append(sock)
        return sock

    monkeypatch.setattr(navigation.websocket, "create_connection", connect)
    return clicked, socket_instances


def test_reveal_clicks_unique_verified_sidebar_row_without_send_or_text_input(monkeypatch):
    clicked, sockets = _setup_reveal(monkeypatch)
    checks = []
    original = navigation._validate_identity

    def checked(window, target, expected_start=None):
        checks.append(expected_start)
        return original(window, target, expected_start)

    monkeypatch.setattr(navigation, "_validate_identity", checked)
    refreshed_window, refreshed_session = navigation.reveal_exact_desktop_chat(WINDOW, SESSION)

    assert clicked["value"] is True
    assert refreshed_window == WINDOW and refreshed_session == SESSION
    assert checks[-1] == 10.0
    methods = [call["method"] for sock in sockets for call in sock.calls]
    assert methods == ["Input.dispatchMouseEvent"] * 3
    assert all(call["params"]["type"] in {"mouseMoved", "mousePressed", "mouseReleased"}
               for sock in sockets for call in sock.calls)


def test_reveal_rejects_ambiguous_exact_sidebar_rows(monkeypatch):
    _setup_reveal(monkeypatch, page_count=2)
    with pytest.raises(ProviderUnavailable, match="one visible"):
        navigation.reveal_exact_desktop_chat(WINDOW, SESSION)


def test_reveal_rejects_occluded_sidebar_row(monkeypatch):
    _setup_reveal(monkeypatch, row={"focused": True, "visible": True, "count": 1,
                                    "links": [{"x": 100, "y": 200, "hitMatches": False,
                                               "visible": True, "focused": True}]})
    with pytest.raises(ProviderUnavailable, match="one visible"):
        navigation.reveal_exact_desktop_chat(WINDOW, SESSION)


def test_reveal_stops_when_focus_is_lost_before_inspection(monkeypatch):
    _setup_reveal(monkeypatch, focused=False)
    with pytest.raises(ProviderUnavailable, match="foreground"):
        navigation.reveal_exact_desktop_chat(WINDOW, SESSION)


def test_reveal_stops_when_focus_is_stolen_after_navigation(monkeypatch):
    clicked, _sockets = _setup_reveal(monkeypatch, active_results=[True, True, True, False])
    with pytest.raises(ProviderUnavailable, match="Focus moved away"):
        navigation.reveal_exact_desktop_chat(WINDOW, SESSION)
    assert clicked["value"] is True


def test_reveal_returns_when_exact_composer_is_already_current(monkeypatch):
    clicked, sockets = _setup_reveal(monkeypatch, initial_composer=True)
    window, session = navigation.reveal_exact_desktop_chat(WINDOW, SESSION)
    assert window == WINDOW and session == SESSION
    assert not clicked["value"]
    assert sockets == []


def test_navigation_capability_requires_unique_owned_listener(monkeypatch, tmp_path):
    from recharge_ai_task import targets

    monkeypatch.setattr(navigation.sys, "platform", "linux")
    monkeypatch.setattr(navigation.shutil, "which", lambda _name: "/usr/bin/xdotool")
    monkeypatch.setattr(targets, "discover_windows", lambda _provider: [WINDOW])
    monkeypatch.setattr(navigation.psutil, "Process", lambda _pid: SimpleNamespace(
        exe=lambda: "/opt/antigravity-app", uids=lambda: SimpleNamespace(real=navigation.os.getuid())))
    monkeypatch.setattr(navigation.subprocess, "check_output", lambda *_args, **_kwargs: "456\n")
    (tmp_path / "DevToolsActivePort").write_text("1234\n")
    monkeypatch.setattr(navigation, "antigravity_desktop_config_dir", lambda: tmp_path)
    monkeypatch.setattr(navigation, "_listener_is_owned", lambda pid, port: (pid, port) == (456, 1234))
    assert navigation.verified_navigation_window() == WINDOW
    monkeypatch.setattr(navigation, "_listener_is_owned", lambda *_args: False)
    assert navigation.verified_navigation_window() is None
    monkeypatch.setattr(targets, "discover_windows", lambda _provider: [WINDOW, WINDOW])
    assert navigation.verified_navigation_window() is None


def test_saved_chat_reveals_then_sends_with_original_policy(monkeypatch):
    from recharge_ai_task import session_delivery

    original = replace(SESSION, send_prompt=True, send_goal=False, custom_prompt="custom",
                       custom_prompt_once="once", prompt_limit=3, goal_limit=4,
                       tracking_key="persistent-key", task_status="Idle", goal_status="No goal")
    refreshed = replace(SESSION, status="Open in Antigravity Desktop", task_status="Idle", goal_status="No goal")
    newer_window = replace(WINDOW, title="Chat title")
    calls = []
    monkeypatch.setattr(navigation, "verified_navigation_window", lambda: WINDOW)
    monkeypatch.setattr(navigation, "reveal_exact_desktop_chat",
                        lambda w, t: calls.append(("reveal", w, t)) or (newer_window, refreshed))
    monkeypatch.setattr(session_delivery, "_send_and_verify_antigravity_window",
                        lambda w, t, m, **kw: calls.append(("send", w, t, m, kw)) or "sent")
    monkeypatch.setattr(session_delivery, "_continue_antigravity_acp",
                        lambda *_a, **_kw: pytest.fail("ACP must not run"))
    assert session_delivery._deliver_antigravity_desktop(original, "Continue", enter_presses=1, key_delay=0.2) == "sent"
    assert [call[0] for call in calls] == ["reveal", "send"]
    sent = calls[1][2]
    assert calls[1][1] == newer_window and sent.status == "Open in Antigravity Desktop"
    assert sent.policy == original.policy and sent.tracking_key == original.tracking_key
    assert calls[1][3:] == ("Continue", {"enter_presses": 1, "key_delay": 0.2})


def test_saved_chat_without_debugger_uses_legacy_acp(monkeypatch):
    from recharge_ai_task import session_delivery

    monkeypatch.setattr(navigation, "verified_navigation_window", lambda: None)
    monkeypatch.setattr(session_delivery, "_continue_antigravity_acp",
                        lambda target, message, **kw: (target, message, kw))
    assert session_delivery._deliver_antigravity_desktop(SESSION, "Continue", manual=True, timeout=7) == (
        SESSION, "Continue", {"timeout": 7})


def test_reveal_failure_never_sends_or_falls_back_to_acp(monkeypatch):
    from recharge_ai_task import session_delivery

    monkeypatch.setattr(navigation, "verified_navigation_window", lambda: WINDOW)
    def fail_reveal(*_args):
        raise ProviderUnavailable("cannot reveal")
    monkeypatch.setattr(navigation, "reveal_exact_desktop_chat", fail_reveal)
    monkeypatch.setattr(session_delivery, "_send_and_verify_antigravity_window",
                        lambda *_a, **_kw: pytest.fail("Must not send"))
    monkeypatch.setattr(session_delivery, "_continue_antigravity_acp",
                        lambda *_a, **_kw: pytest.fail("Must not use ACP"))
    with pytest.raises(ProviderUnavailable, match="cannot reveal"):
        session_delivery._deliver_antigravity_desktop(SESSION, "Continue", manual=True)


@pytest.mark.parametrize(("field", "status"), [("task_status", "Running"), ("goal_status", "Paused"),
                                                ("goal_status", "Complete")])
def test_automatic_delivery_rechecks_state_after_reveal(monkeypatch, field, status):
    from recharge_ai_task import session_delivery
    from recharge_ai_task.target_delivery import DeliverySkipped

    monkeypatch.setattr(navigation, "verified_navigation_window", lambda: WINDOW)
    monkeypatch.setattr(navigation, "reveal_exact_desktop_chat",
                        lambda *_args: (WINDOW, replace(SESSION, **{field: status})))
    monkeypatch.setattr(session_delivery, "_send_and_verify_antigravity_window",
                        lambda *_a, **_kw: pytest.fail("Must not send"))
    monkeypatch.setattr(session_delivery, "_continue_antigravity_acp",
                        lambda *_a, **_kw: pytest.fail("Must not use ACP"))
    with pytest.raises(DeliverySkipped) as skipped:
        session_delivery._deliver_antigravity_desktop(SESSION, "Continue")
    assert getattr(skipped.value.target, field) == status


def test_open_session_reveals_exact_chat_with_verified_capability(monkeypatch):
    from recharge_ai_task import session_delivery

    monkeypatch.setattr(session_delivery, "validate_session", lambda target: target)
    monkeypatch.setattr(session_delivery, "is_antigravity_desktop_session", lambda _target: True)
    monkeypatch.setattr(navigation, "verified_navigation_window", lambda: WINDOW)
    calls = []
    monkeypatch.setattr(navigation, "reveal_exact_desktop_chat", lambda w, t: calls.append((w, t)))
    session_delivery.open_session(SESSION)
    assert calls == [(WINDOW, SESSION)]


def test_open_session_without_capability_only_raises_window(monkeypatch):
    from recharge_ai_task import session_delivery, targets

    monkeypatch.setattr(session_delivery, "validate_session", lambda target: target)
    monkeypatch.setattr(session_delivery, "is_antigravity_desktop_session", lambda _target: True)
    monkeypatch.setattr(navigation, "verified_navigation_window", lambda: None)
    monkeypatch.setattr(targets, "discover_windows", lambda _provider: [WINDOW])
    monkeypatch.setattr(session_delivery.sys, "platform", "linux")
    monkeypatch.setattr(session_delivery.shutil, "which", lambda _name: "/usr/bin/xdotool")
    calls = []
    monkeypatch.setattr(session_delivery.subprocess, "Popen", lambda args, **kw: calls.append(args))
    session_delivery.open_session(SESSION)
    assert calls == [["xdotool", "windowactivate", WINDOW.id]]
