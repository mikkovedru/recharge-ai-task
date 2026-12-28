"""Antigravity X11 input must target a verified composer."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi

from recharge_ai_task import scoped_accessibility, session_catalog, session_delivery, target_delivery, wayland_input
from recharge_ai_task.domain.errors import DeliveryUncertain, ProviderUnavailable
from recharge_ai_task.targets import Target


WINDOW = Target("window", "123", "Chat title", instance=":0:456", pid=456, provider="antigravity")


def test_native_focus_request_uses_scoped_component_interface():
    calls = []
    bus = SimpleNamespace(owner=":1.42", call=lambda *args: calls.append(args) or (True,))
    node = scoped_accessibility.Accessible(bus, ":1.42", "/composer")
    assert node.queryComponent().grabFocus() is True
    assert calls == [(":1.42", "/composer", "org.a11y.atspi.Component", "GrabFocus", None, ())]


def test_antigravity_native_accessibility_error_names_correct_provider(monkeypatch):
    monkeypatch.setattr(scoped_accessibility, "ApplicationBus", lambda: (_ for _ in ()).throw(
        scoped_accessibility.AccessibilityUnavailable("Codex is not registered")))
    with pytest.raises(RuntimeError, match="Antigravity native accessibility is unavailable") as exc:
        wayland_input.verify_focused_composer(WINDOW)
    assert "Codex" not in str(exc.value)


def test_antigravity_window_requires_unique_active_chat_prefix(monkeypatch):
    fresh = Target("session", "chat-1", "Chat title", instance="/profile", provider="antigravity",
                   status="Open in Antigravity Desktop")
    other = replace(fresh, id="chat-2", title="Chat title extended")
    monkeypatch.setattr(session_catalog, "_read_antigravity_sessions", lambda *_args, **_kwargs: [fresh, other])
    monkeypatch.setattr(target_delivery, "_send_window", lambda *_args, **_kwargs: pytest.fail("must not type"))
    with pytest.raises(ProviderUnavailable, match="exact active Antigravity chat"):
        session_delivery._send_and_verify_antigravity_window(WINDOW, fresh, "message")


def test_antigravity_x11_unverified_composer_withholds_before_typing(monkeypatch):
    monkeypatch.setattr(target_delivery.sys, "platform", "linux")
    monkeypatch.setattr(target_delivery, "discover_windows", lambda *_args, **_kwargs: [WINDOW])
    commands = []
    monkeypatch.setattr(target_delivery.subprocess, "run", lambda args, **kwargs: commands.append(args))
    monkeypatch.setattr(target_delivery.subprocess, "check_output", lambda *_args, **_kwargs: WINDOW.id)
    monkeypatch.setattr(wayland_input, "verify_focused_composer", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("not accessible")))

    with pytest.raises(ProviderUnavailable, match="focused empty Antigravity composer"):
        target_delivery._send_window(WINDOW, "message", 1, 0)
    assert [command[1] for command in commands] == ["windowactivate"]


def test_antigravity_x11_changed_composer_does_not_submit(monkeypatch):
    monkeypatch.setattr(target_delivery.sys, "platform", "linux")
    monkeypatch.setattr(target_delivery, "discover_windows", lambda *_args, **_kwargs: [WINDOW])
    commands = []
    monkeypatch.setattr(target_delivery.subprocess, "run", lambda args, **kwargs: commands.append(args))
    monkeypatch.setattr(target_delivery.subprocess, "check_output", lambda *_args, **_kwargs: WINDOW.id)
    def verify(_window, *, expected_text="", focus_if_needed=False):
        if expected_text:
            raise RuntimeError("composer changed")
    monkeypatch.setattr(wayland_input, "verify_focused_composer", verify)
    monkeypatch.setattr(target_delivery, "_press_window_submit", lambda *_args, **_kwargs: pytest.fail("must not submit"))

    with pytest.raises(DeliveryUncertain):
        target_delivery._send_window(WINDOW, "message", 1, 0)
    assert [command[1] for command in commands] == ["windowactivate", "type"]


@pytest.mark.parametrize("focus_result,focus_sticks", [(False, False), (True, False)])
def test_antigravity_x11_focus_failure_withholds_before_typing(monkeypatch, focus_result, focus_sticks):
    required = {Atspi.StateType.SHOWING, Atspi.StateType.EDITABLE, Atspi.StateType.ENABLED}
    focus_requests = []

    class Composer:
        name = "Message input"

        def getRoleName(self):
            return "combo box"

        def getState(self):
            return SimpleNamespace(contains=lambda state: state in required)

        def get_interfaces(self):
            return ["org.a11y.atspi.EditableText", "org.a11y.atspi.Component"]

        def get_text(self):
            return ""

        def queryComponent(self):
            return self

        def grabFocus(self):
            focus_requests.append(True)
            if focus_sticks:
                required.add(Atspi.StateType.FOCUSED)
            return focus_result

    frame = SimpleNamespace(name=WINDOW.title)
    monkeypatch.setattr(scoped_accessibility, "ApplicationBus", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(wayland_input, "frames", lambda *_: [frame])
    monkeypatch.setattr(wayland_input, "nodes", lambda *_: [Composer()])
    monkeypatch.setattr(target_delivery.sys, "platform", "linux")
    monkeypatch.setattr(target_delivery, "discover_windows", lambda *_args, **_kwargs: [WINDOW])
    commands = []
    monkeypatch.setattr(target_delivery.subprocess, "run", lambda args, **kwargs: commands.append(args))
    monkeypatch.setattr(target_delivery.subprocess, "check_output", lambda *_args, **_kwargs: WINDOW.id)
    with pytest.raises(ProviderUnavailable, match="focused empty Antigravity composer"):
        target_delivery._send_window(WINDOW, "message", 1, 0)
    assert focus_requests == [True]
    assert [command[1] for command in commands] == ["windowactivate"]


def test_antigravity_composer_focus_request_is_verified(monkeypatch):
    required = {Atspi.StateType.SHOWING, Atspi.StateType.EDITABLE, Atspi.StateType.ENABLED}
    focus_requests = []

    class Composer:
        name = "Message input"

        def getRoleName(self):
            return "combo box"

        def getState(self):
            return SimpleNamespace(contains=lambda state: state in required)

        def get_interfaces(self):
            return ["org.a11y.atspi.EditableText", "org.a11y.atspi.Component"]

        def get_text(self):
            return ""

        def queryComponent(self):
            return self

        def grabFocus(self):
            focus_requests.append(True)
            required.add(Atspi.StateType.FOCUSED)
            return True

    frame = SimpleNamespace(name=WINDOW.title)
    monkeypatch.setattr(scoped_accessibility, "ApplicationBus", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(wayland_input, "frames", lambda *_: [frame])
    monkeypatch.setattr(wayland_input, "nodes", lambda *_: [Composer()])
    wayland_input.verify_focused_composer(WINDOW, focus_if_needed=True)
    assert focus_requests == [True]
    required.remove(Atspi.StateType.FOCUSED)
    with pytest.raises(RuntimeError, match="not focused"):
        wayland_input.verify_focused_composer(WINDOW, expected_text="")
    assert focus_requests == [True]  # Post-input verification never restores focus.


def test_antigravity_existing_draft_is_not_focused_or_changed(monkeypatch):
    required = {Atspi.StateType.SHOWING, Atspi.StateType.EDITABLE, Atspi.StateType.ENABLED}

    class Composer:
        name = "Message input"

        def getRoleName(self):
            return "combo box"

        def getState(self):
            return SimpleNamespace(contains=lambda state: state in required)

        def get_interfaces(self):
            return ["org.a11y.atspi.EditableText", "org.a11y.atspi.Component"]

        def get_text(self):
            return "existing draft"

        def queryComponent(self):
            pytest.fail("must not focus a composer containing a draft")

    frame = SimpleNamespace(name=WINDOW.title)
    monkeypatch.setattr(scoped_accessibility, "ApplicationBus", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(wayland_input, "frames", lambda *_: [frame])
    monkeypatch.setattr(wayland_input, "nodes", lambda *_: [Composer()])
    with pytest.raises(RuntimeError, match="expected draft"):
        wayland_input.verify_focused_composer(WINDOW, focus_if_needed=True)


@pytest.mark.parametrize("focused,text,expected,passes", [
    (True, "", "", True),
    (False, "", "", False),
    (True, "existing draft", "", False),
    (True, "message", "message", True),
    (True, "different", "message", False),
])
def test_antigravity_composer_check_requires_focus_and_exact_text(monkeypatch, focused, text, expected, passes):
    required = {Atspi.StateType.SHOWING, Atspi.StateType.EDITABLE,
                Atspi.StateType.ENABLED}
    if focused:
        required.add(Atspi.StateType.FOCUSED)

    class Composer:
        name = "Message input"

        def getRoleName(self):
            return "combo box"

        def getState(self):
            return type("State", (), {"contains": lambda self, state: state in required})()

        def get_interfaces(self):
            return ["org.a11y.atspi.EditableText"]

        def get_text(self):
            return text

    frame = type("Frame", (), {"name": WINDOW.title})()
    monkeypatch.setattr(scoped_accessibility, "ApplicationBus", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(wayland_input, "frames", lambda *_: [frame])
    monkeypatch.setattr(wayland_input, "nodes", lambda *_: [Composer()])
    if passes:
        wayland_input.verify_focused_composer(WINDOW, expected_text=expected)
    else:
        with pytest.raises(RuntimeError):
            wayland_input.verify_focused_composer(WINDOW, expected_text=expected)


def test_antigravity_composer_check_rejects_focused_empty_code_editor(monkeypatch):
    required = {Atspi.StateType.SHOWING, Atspi.StateType.EDITABLE, Atspi.StateType.ENABLED,
                Atspi.StateType.MULTI_LINE, Atspi.StateType.FOCUSED}

    class CodeEditor:
        name = "Code editor"

        def getRoleName(self):
            return "text"

        def getState(self):
            return SimpleNamespace(contains=lambda state: state in required)

        def get_interfaces(self):
            return ["org.a11y.atspi.EditableText"]

        def get_text(self):
            return ""

    frame = SimpleNamespace(name=WINDOW.title)
    monkeypatch.setattr(scoped_accessibility, "ApplicationBus", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(wayland_input, "frames", lambda *_: [frame])
    monkeypatch.setattr(wayland_input, "nodes", lambda *_: [CodeEditor()])
    with pytest.raises(wayland_input.NativeComposerUnavailable, match="not exposed"):
        wayland_input.verify_focused_composer(WINDOW)
