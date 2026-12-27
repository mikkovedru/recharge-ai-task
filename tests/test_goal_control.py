"""Native goal control and automatic recovery, with no real chat mutations."""
from copy import deepcopy
from dataclasses import replace
import socket
import os
import sys

import pytest

from recharge_ai_task import goal_control, target_delivery as delivery
from recharge_ai_task.codex_ipc import DeliveryUncertain, DesktopIPC
from recharge_ai_task.goal_control import NativeGoals
from recharge_ai_task.targets import Target

GOAL = {"threadId": "chosen", "objective": "Original objective", "createdAt": 1,
        "updatedAt": 2, "status": "usageLimited", "tokenBudget": 200,
        "tokensUsed": 75, "timeUsedSeconds": 123}
TARGET = Target("thread", "chosen", "Chosen chat", instance="/profile", endpoint="/profile/ipc/ipc.sock")


class GoalServer:
    def __init__(self, goal=None):
        self.goal = deepcopy(GOAL if goal is None else goal)
        self.calls = []
    def activate_owner(self):
        self.goal["status"] = "active"
    def call(self, method, params):
        self.calls.append((method, params))
        if method == "thread/goal/set":
            self.goal["status"] = params["status"]
        return {"goal": deepcopy(self.goal)}


def controller(server):
    result = NativeGoals("/profile")
    result.server = server
    return result


def test_native_resume_verifies_identity_accounting_and_status():
    server = GoalServer()
    assert controller(server).resume("chosen", GOAL, activate=server.activate_owner)
    assert server.calls == [
        ("thread/goal/get", {"threadId": "chosen"}),
        ("thread/goal/get", {"threadId": "chosen"})]
    assert server.goal == {**GOAL, "status": "active"}


@pytest.mark.parametrize("change", [
    {"status": "paused"}, {"status": "blocked"}, {"status": "complete"},
    {"status": "budgetLimited"}, {"objective": "Replacement"},
    {"createdAt": 5}, {"tokenBudget": 10}])
def test_recheck_respects_user_changes(change):
    server = GoalServer({**GOAL, **change})
    assert not controller(server).resume("chosen", GOAL, activate=server.activate_owner)
    assert not any(method.endswith("/set") for method, _ in server.calls)


@pytest.mark.parametrize("failure", ["timeout", "wrong-thread", "not-active", "accounting", "budget", "malformed"])
def test_unconfirmed_activation_is_never_success(failure):
    server = GoalServer()
    def activate():
        server.activate_owner()
        if failure == "timeout": raise DeliveryUncertain("lost response")
        if failure == "wrong-thread": server.goal["threadId"] = "other"
        if failure == "not-active": server.goal["status"] = "paused"
        if failure == "accounting": server.goal["tokensUsed"] = 0
        if failure == "budget": server.goal["tokenBudget"] = 999
        if failure == "malformed": server.goal = None
    with pytest.raises(DeliveryUncertain):
        controller(server).resume("chosen", GOAL, activate=activate)
    assert not any(method.endswith("/set") for method, _ in server.calls)


@pytest.mark.parametrize("response", [{}, {"goal": []}, {"goal": {"threadId": "other", "status": "active"}}, {"goal": {"threadId": "chosen", "status": ""}}])
def test_unknown_goal_state_is_not_no_goal(response):
    server = GoalServer()
    server.call = lambda *args: response
    with pytest.raises(ValueError): controller(server).get("chosen")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux daemon sockets")
def test_profile_is_verified_before_using_daemon(monkeypatch, tmp_path):
    first, second = tmp_path / "a.sock", tmp_path / "b.sock"
    sockets = []
    for path in (first, second):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path)); sockets.append(sock)
    entered, closed = [], []
    class Server:
        def __init__(self, path): self.path = path
        def __enter__(self):
            from pathlib import Path
            entered.append(self.path)
            self.home = Path("/wrong" if self.path == str(first) else "/profile")
            return self
        def __exit__(self, *args): closed.append(self.path)
    monkeypatch.setattr(goal_control.Path, "glob", lambda *args: [first, second])
    monkeypatch.setattr(goal_control, "AppServer", Server)
    try:
        with NativeGoals("/profile") as goals: assert goals.server.path == str(second)
        assert entered == [str(first), str(second)] and closed == entered
    finally:
        for sock in sockets: sock.close()


def install_recovery(monkeypatch, *, status="usageLimited", task="systemError", snapshot_goal=None, send_error=None):
    state = {"goal": None if status is None else {**GOAL, "status": status}, "resumes": 0, "sent": [], "desktop_goal": snapshot_goal or status, "steered": []}
    class Goals:
        def __init__(self, *args): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, thread): return deepcopy(state["goal"])
        def resume(self, thread, expected, *, activate, allow_paused=False, allow_active=False):
            assert expected["status"] != "paused" or allow_paused
            activate()
            return True
    class Desktop:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def owner(self, thread): assert thread == "chosen"; return "exact-owner"
        def status_snapshot(self, thread, owner):
            return {"task": None if task is None else {"type": task}, "goal": state["desktop_goal"]}
        def resume_goal(self, target, expected):
            assert target.id == "chosen" and expected == state["goal"]
            state["resumes"] += 1
            state["goal"]["status"] = "active"
            state["desktop_goal"] = "active"
        def steer(self, thread, text, owner):
            state["steered"].append(text)
            return self.send(thread, text, owner)
        def send(self, thread, text, owner):
            assert owner == "exact-owner" and thread == "chosen"
            state["sent"].append(text)
            if send_error: raise send_error
    monkeypatch.setattr(goal_control, "NativeGoals", Goals)
    monkeypatch.setattr(delivery, "DesktopIPC", Desktop)
    return state


def test_quota_goal_uses_native_activation_and_normal_text(monkeypatch):
    state = install_recovery(monkeypatch)
    result = delivery.recover_target(TARGET, "Continue")
    assert result.success and "verified" in result.detail
    assert state["resumes"] == 1 and state["sent"] == ["Continue"]
    assert state["goal"]["status"] == "active"


@pytest.mark.parametrize("version", [11, 12, 13, 99, 1000])
@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("unknown_status", [None, "task", "goal"])
def test_quota_recovery_consumes_compatible_desktop_snapshots(monkeypatch, version, manual, unknown_status):
    state = install_recovery(monkeypatch)
    follows = []

    def snapshot(self, thread, owner):
        # Exercise the real private-protocol adapter, including the post-resume
        # snapshot, without connecting to or changing an existing user chat.
        observer = DesktopIPC("unused", timeout=.5)
        observer.client_id = "observer"
        observer._write = follows.append
        observer._message = lambda *a, **kw: {
            "type": "broadcast", "method": "thread-stream-state-changed",
            "version": version, "sourceClientId": owner,
            "params": {"hostId": "local", "conversationId": thread,
                "change": {"type": "snapshot", "revision": 1,
                    "conversationState": {"id": thread, "hostId": "local",
                        "threadRuntimeStatus": {"type": "futureTask" if unknown_status == "task" else "systemError"},
                        "threadGoal": {**state["goal"], "status": "futureGoal"} if unknown_status == "goal" else state["goal"],
                        "futureStateField": "Ignored"}}}}
        return observer.status_snapshot(thread, owner)

    monkeypatch.setattr(delivery.DesktopIPC, "status_snapshot", snapshot)
    result = delivery.recover_target(TARGET, "Continue", manual=manual)
    if unknown_status:
        assert not result.success and "is incompatible" in result.detail
        assert not state["resumes"] and not state["sent"]
        assert [message["params"]["following"] for message in follows] == [True, False]
        return
    assert result.success and "verified" in result.detail
    assert state["resumes"] == 1 and state["sent"] == ["Continue"]
    assert state["goal"]["status"] == "active"
    assert [message["params"]["following"] for message in follows] == [True, False, True, False]


@pytest.mark.parametrize("status", ["paused", "blocked", "budgetLimited", "complete"])
def test_non_quota_goals_are_left_alone(monkeypatch, status):
    state = install_recovery(monkeypatch, status=status)
    result = delivery.recover_target(TARGET, "Continue")
    assert result.success and "Skipped" in result.detail
    assert not state["sent"] and not state["resumes"]


@pytest.mark.parametrize("status", [None, "active"])
def test_no_goal_and_active_goal_use_normal_continuation(monkeypatch, status):
    state = install_recovery(monkeypatch, status=status, task="idle")
    assert delivery.recover_target(TARGET, "Custom signal").success
    assert state["sent"] == ["Custom signal"] and not state["resumes"]


def test_stale_null_owner_goal_snapshot_keeps_matching_persisted_active_goal(monkeypatch):
    state = install_recovery(monkeypatch, task="systemError")
    monkeypatch.setattr(
        delivery.DesktopIPC,
        "status_snapshot",
        lambda self, thread, owner: {
            "task": {"type": "systemError"}, "goal": None,
            "goal_available": True, "goal_current": False,
        },
    )
    result = delivery.recover_target(TARGET, "Continue")
    assert result.success and state["goal"]["status"] == "active"
    assert result.target.goal_status == "Active"
    assert state["resumes"] == 1 and state["sent"] == ["Continue"]


def test_already_active_persisted_goal_with_null_owner_snapshot_is_satisfied(monkeypatch):
    state = install_recovery(monkeypatch, status="active", task="idle")
    monkeypatch.setattr(
        delivery.DesktopIPC,
        "status_snapshot",
        lambda self, thread, owner: {
            "task": {"type": "idle"}, "goal": None,
            "goal_available": True, "goal_current": False,
        },
    )
    result = delivery.recover_target(TARGET, "", send_prompt=False)
    assert result.success and result.skipped
    assert result.target.goal_status == "Active"
    assert state["resumes"] == 0 and state["sent"] == []


def test_scheduled_goal_identity_change_is_rejected_before_activation(monkeypatch):
    state = install_recovery(monkeypatch, task="systemError")
    expected = {**GOAL, "goalId": "old-goal"}
    result = delivery.recover_target(TARGET, "Continue", send_prompt=False, expected_goal=expected)
    assert not result.success and result.retryable
    assert state["resumes"] == 0 and state["sent"] == []


def test_running_tasks_and_completed_cache_are_not_disturbed(monkeypatch):
    state = install_recovery(monkeypatch, task="active")
    assert "already running" in delivery.recover_target(TARGET, "Continue").detail
    assert not state["sent"] and not state["resumes"]
    state = install_recovery(monkeypatch, status=None, snapshot_goal="complete", task="idle")
    assert "complete" in delivery.recover_target(TARGET, "Continue").detail
    assert not state["sent"]


def test_unavailable_task_state_fails_closed(monkeypatch):
    state = install_recovery(monkeypatch, task=None)
    assert not delivery.recover_target(TARGET, "Continue").success
    assert not state["sent"] and not state["resumes"]


def test_confirmed_send_failure_does_not_repeat_native_activation(monkeypatch):
    state = install_recovery(monkeypatch, send_error=RuntimeError("no-client-found"))
    result = delivery.recover_target(TARGET, "Continue")
    assert not result.success and result.retryable and state["resumes"] == 1
    delivery.recover_target(TARGET, "Continue")
    assert state["resumes"] == 1


def test_uncertain_continuation_is_not_retryable(monkeypatch):
    state = install_recovery(monkeypatch, send_error=DeliveryUncertain("Lost acknowledgement"))
    result = delivery.recover_target(TARGET, "Continue")
    assert not result.success and not result.retryable and state["resumes"] == 1


def test_unknown_profile_goal_state_does_not_fall_back_to_text(monkeypatch):
    install_recovery(monkeypatch)
    class Missing:
        def __init__(self, *args): pass
        def __enter__(self): raise RuntimeError("Profile daemon unavailable")
        def __exit__(self, *args): pass
    monkeypatch.setattr(goal_control, "NativeGoals", Missing)
    result = delivery.recover_target(TARGET, "Continue")
    assert not result.success and "unavailable" in result.detail


def test_window_target_cannot_guess_goal(monkeypatch):
    monkeypatch.setattr(delivery, "_send_window", lambda *args: pytest.fail("Typed into a window"))
    result = delivery.recover_target(replace(TARGET, kind="window"), "Continue")
    assert not result.success and not result.retryable and "chat ID" in result.detail


def test_post_send_goal_verification_failure_does_not_retry(monkeypatch):
    state = install_recovery(monkeypatch)
    original = delivery.DesktopIPC
    class Pausing(original):
        def send(self, *args):
            super().send(*args)
            state["goal"]["status"] = "paused"
    monkeypatch.setattr(delivery, "DesktopIPC", Pausing)
    result = delivery.recover_target(TARGET, "Continue")
    assert not result.success and not result.retryable
    assert state["sent"] == ["Continue"]


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_LIVE_TESTS") != "1", reason="Requires the installed native Codex backend")
@pytest.mark.parametrize("status", ["usageLimited", "paused"])
@pytest.mark.parametrize("goal_only,active_turn", [(False, False), (True, False), (True, True)])
def test_native_api_reactivates_shared_goal_without_loading_second_copy(tmp_path, monkeypatch, status, goal_only, active_turn):
    import json
    import os
    import queue
    import sqlite3
    import subprocess
    import threading
    import time
    from pathlib import Path
    binary = Path("/usr/lib/chatgpt/resources/codex")
    if not binary.exists(): pytest.skip("Installed Codex backend unavailable")
    # A local HTTP fixture holds a real turn open for the active-prompt case.
    # No request can reach an external model service.
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    entered, release = threading.Event(), threading.Event()
    class HoldRequest(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            entered.set()
            release.wait(20)
            self.send_response(503)
            self.end_headers()
        def log_message(self, *args): pass
    http = ThreadingHTTPServer(("127.0.0.1", 0), HoldRequest) if active_turn else None
    http_thread = threading.Thread(target=http.serve_forever, daemon=True) if http else None
    if http_thread: http_thread.start()
    base_url = f"http://127.0.0.1:{http.server_port}/v1" if http else "http://127.0.0.1:9/v1"
    # Both backend processes and all goal data belong to the fixture.
    (tmp_path / "config.toml").write_text(
        'model="fixture"\nmodel_provider="fixture"\n[model_providers.fixture]\n'
        f'name="Offline fixture"\nbase_url="{base_url}"\n'
        'wire_api="responses"\nrequires_openai_auth=false\n')
    class RPC:
        def __init__(self):
            self.process = subprocess.Popen([str(binary), "app-server"],
                env=dict(os.environ, CODEX_HOME=str(tmp_path)), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.messages, self.counter = queue.Queue(), 0
            def read():
                for line in self.process.stdout:
                    try: self.messages.put(json.loads(line))
                    except ValueError: continue
            self.reader = threading.Thread(target=read, daemon=True)
            self.reader.start()
        def initialize(self):
            self.call("initialize", {"clientInfo": {"name": "recharge-native-fixture", "version": "1"}})
            self.process.stdin.write(json.dumps({"method": "initialized"}) + "\n")
            self.process.stdin.flush()
        def call(self, method, params):
            self.counter += 1
            self.process.stdin.write(json.dumps({"id": self.counter, "method": method, "params": params}) + "\n")
            self.process.stdin.flush()
            deadline = time.monotonic() + 8
            while True:
                result = self.messages.get(timeout=max(.01, deadline - time.monotonic()))
                if result.get("id") == self.counter:
                    assert "error" not in result, result
                    return result["result"]
                assert time.monotonic() < deadline
        def close(self):
            self.process.terminate()
            self.process.wait(timeout=5)
            self.reader.join(2)
    original, control = RPC(), None
    try:
        original.initialize()
        control = RPC()
        control.initialize()
        thread_id = original.call("thread/start", {"cwd": str(tmp_path), "model": "fixture",
            "modelProvider": "fixture", "approvalPolicy": "never", "sandbox": "read-only"})["thread"]["id"]
        original.call("thread/goal/set", {"threadId": thread_id, "objective": "Fixture objective",
            "tokenBudget": 200, "status": "paused"})
        # Seed a quota-stopped fixture; production code never writes SQLite.
        database = next(tmp_path.glob("goals_*.sqlite"))
        with sqlite3.connect(database) as db:
            db.execute("UPDATE thread_goals SET status=?,tokens_used=75,time_used_seconds=123 WHERE thread_id=?",
                       ("usage_limited" if status == "usageLimited" else "paused", thread_id))
        active_id = None
        if active_turn:
            active_id = original.call("turn/start", {"threadId": thread_id,
                "input": [{"type": "text", "text": "Hold this fixture turn", "text_elements": []}]})["turn"]["id"]
            assert entered.wait(5), "Offline model fixture never received the turn"
        native = NativeGoals(str(tmp_path))
        native.server = control
        before = native.get(thread_id)
        assert before["status"] == status
        assert control.call("thread/loaded/list", {})["data"] == []
        if active_turn:
            class ExistingNative:
                def __init__(self, *_): pass
                def __enter__(self): return native
                def __exit__(self, *_): pass
            class ExistingOwner:
                def __init__(self, *args, **kwargs): pass
                def __enter__(self): return self
                def __exit__(self, *_): pass
                def owner(self, thread):
                    assert thread == thread_id
                    return "fixture-owner"
                def status_snapshot(self, thread, owner):
                    current = original.call("thread/read", {"threadId": thread, "includeTurns": True})["thread"]
                    assert current["status"]["type"] == "active"
                    return {"task": current["status"], "goal": original.call("thread/goal/get", {"threadId": thread})["goal"]["status"]}
                def resume_goal(self, target, expected):
                    original.call("thread/goal/set", {"threadId": target.id, "status": "active"})
                def send(self, *args): pytest.fail("Sent an unwanted prompt")
            monkeypatch.setattr(goal_control, "NativeGoals", ExistingNative)
            monkeypatch.setattr(delivery, "DesktopIPC", ExistingOwner)
            target = Target("thread", thread_id, "Fixture", instance=str(tmp_path),
                endpoint=str(tmp_path / "ipc/ipc.sock"), send_prompt=False, send_goal=True)
            result = delivery.send_signals([target], "", manual=True)[0]
            assert result.success and not result.skipped, result.detail
            assert "current turn continues" in result.detail
        else:
            assert native.resume(thread_id, before, activate=lambda: original.call("thread/goal/set", {"threadId": thread_id, "status": "active"}), allow_paused=(status == "paused"))
        after = original.call("thread/goal/get", {"threadId": thread_id})["goal"]
        assert after["status"] == "active"
        for key in ("threadId", "objective", "createdAt", "tokenBudget", "tokensUsed", "timeUsedSeconds"):
            if active_turn and key in ("tokensUsed", "timeUsedSeconds"):
                assert after[key] >= before[key]
            else:
                assert after[key] == before[key]
        assert control.call("thread/loaded/list", {})["data"] == []
        if active_turn:
            current = original.call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]
            assert current["status"]["type"] == "active"
            assert current["turns"][-1]["id"] == active_id
        elif not goal_only:
            turn = original.call("turn/start", {"threadId": thread_id,
                "input": [{"type": "text", "text": "Continue", "text_elements": []}]})["turn"]
            assert turn["status"] == "inProgress"
        else:
            # Goal-only never submits an empty turn. This fixture exercises the
            # native backend state; the UI tests cover its Resume goal button.
            current = original.call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]
            # The native dispatcher may immediately create its own goal turn;
            # no user message should be manufactured by the adapter.
            assert len(current["turns"]) <= 1
            assert all(item.get("type") != "userMessage" for turn in current["turns"] for item in turn["items"])
        assert original.call("thread/goal/get", {"threadId": thread_id})["goal"]["status"] == "active"
        assert control.call("thread/loaded/list", {})["data"] == []
    finally:
        original.close()
        if control is not None: control.close()
        release.set()
        if http:
            http.shutdown(); http.server_close(); http_thread.join(2)


def test_mismatched_desktop_profile_never_changes_a_goal(monkeypatch):
    state = install_recovery(monkeypatch)
    result = delivery.recover_target(replace(TARGET, endpoint="/other/ipc/ipc.sock"), "Continue")
    assert not result.success and "does not match" in result.detail
    assert not state["sent"] and not state["resumes"]


def test_closed_selected_chat_opens_only_its_deeplink(monkeypatch):
    state = install_recovery(monkeypatch)
    original, calls, opened = delivery.DesktopIPC, [], []
    class Closed(original):
        def owner(self, thread):
            calls.append(thread)
            if len(calls) == 1: raise RuntimeError("no-client-found")
            return super().owner(thread)
    monkeypatch.setattr(delivery, "DesktopIPC", Closed)
    monkeypatch.setattr(delivery, "open_target", lambda target: opened.append(target))
    target = replace(TARGET, deeplink="codex://threads/chosen")
    assert delivery.recover_target(target, "Continue").success
    assert opened == [target] and calls == ["chosen", "chosen"]
    assert state["resumes"] == 1


def test_startup_checks_are_cancellable_between_targets(monkeypatch):
    state = install_recovery(monkeypatch)
    class Stop:
        calls = 0
        def is_set(self):
            self.calls += 1
            return self.calls > 1
    candidates, errors = goal_control.quota_stopped_targets([TARGET, replace(TARGET, id="another")], Stop())
    assert candidates == {TARGET.key} and not errors


def test_unavailable_profile_is_checked_once_per_startup_batch(monkeypatch):
    calls = []
    class Missing:
        def __init__(self, home): calls.append(home)
        def __enter__(self): raise RuntimeError("Unavailable")
        def __exit__(self, *args): pass
    monkeypatch.setattr(goal_control, "NativeGoals", Missing)
    candidates, errors = goal_control.quota_stopped_targets([TARGET, replace(TARGET, id="another")])
    assert not candidates and len(errors) == 2 and calls == [TARGET.instance]


def test_manual_action_resumes_paused_goal_preserving_accounting(monkeypatch):
    state = install_recovery(monkeypatch, status="paused", task="idle")
    result = delivery.recover_target(TARGET, "Custom signal", manual=True)
    assert result.success and not result.skipped and "activation verified" in result.detail
    assert state["resumes"] == 1 and state["sent"] == ["Custom signal"]
    assert state["goal"] == {**GOAL, "status": "active"}


def test_native_paused_resume_requires_explicit_permission_and_unchanged_status():
    paused = {**GOAL, "status": "paused"}
    server = GoalServer(paused)
    assert not controller(server).resume("chosen", paused, activate=server.activate_owner)
    assert controller(server).resume("chosen", paused, activate=server.activate_owner, allow_paused=True)
    # A fresh pause after a usage-limited snapshot is a new user decision.
    server = GoalServer(paused)
    assert not controller(server).resume("chosen", GOAL, activate=server.activate_owner, allow_paused=True)
    assert not any(method.endswith("/set") for method, _ in server.calls)


@pytest.mark.parametrize("status", ["blocked", "budgetLimited", "complete"])
def test_manual_recovery_respects_other_protected_states(monkeypatch, status):
    state = install_recovery(monkeypatch, status=status)
    result = delivery.recover_target(TARGET, "Continue", manual=True)
    assert result.success and result.skipped and status in result.detail
    assert not state["sent"] and not state["resumes"]


def test_manual_empty_signal_never_activates_goal(monkeypatch):
    state = install_recovery(monkeypatch, status="paused")
    assert not delivery.recover_target(TARGET, " ", manual=True).success
    assert not state["sent"] and not state["resumes"]


@pytest.mark.parametrize("prompt,goal,expected", [(True, False, ["Custom"]), (False, True, []), (True, True, ["Custom"]), (False, False, [])])
def test_independent_signal_actions(monkeypatch, prompt, goal, expected):
    state = install_recovery(monkeypatch, status="paused", task="idle")
    target = replace(TARGET, send_prompt=prompt, send_goal=goal)
    result = delivery.send_signals([target], "Custom", manual=True)[0]
    assert result.success and state["sent"] == expected
    assert state["resumes"] == int(goal)
    assert result.skipped == (not prompt and not goal)


def test_goal_only_accepts_empty_prompt_and_never_sends_text(monkeypatch):
    state = install_recovery(monkeypatch, status="paused", task="idle")
    result = delivery.send_signals([replace(TARGET, send_prompt=False, send_goal=True)], "", manual=True)[0]
    assert result.success and state["sent"] == [] and "no prompt" in result.detail


def test_goal_activation_precedes_prompt(monkeypatch):
    state = install_recovery(monkeypatch, status="paused", task="idle")
    original = delivery.DesktopIPC
    class Ordered(original):
        def send(self, *args):
            assert state["goal"]["status"] == "active" and state["resumes"] == 1
            super().send(*args)
    monkeypatch.setattr(delivery, "DesktopIPC", Ordered)
    result = delivery.send_signals([replace(TARGET, send_prompt=True, send_goal=True)], "Custom", manual=True)[0]
    assert result.success and state["sent"] == ["Custom"]


def test_unavailable_task_blocks_goal_and_message_until_loaded(monkeypatch):
    state = install_recovery(monkeypatch, status="paused", task=None)
    result = delivery.send_signals([replace(TARGET, send_prompt=True, send_goal=True)], "Custom", manual=True)[0]
    assert not result.success and state["sent"] == []
    assert result.completed_actions == ()


@pytest.mark.parametrize("prompt", [False, True])
def test_missing_goal_never_uses_empty_continuation(monkeypatch, prompt):
    state = install_recovery(monkeypatch, status=None, task="idle")
    result = delivery.send_signals([replace(TARGET, send_prompt=prompt, send_goal=True)], "Custom", manual=True)[0]
    assert result.success and state["sent"] == (["Custom"] if prompt else [])
    assert result.skipped == (not prompt)


def test_goal_only_never_starts_or_steers_a_turn(monkeypatch):
    state = install_recovery(monkeypatch, status="paused", task="idle")
    original = delivery.DesktopIPC
    class Strict(original):
        def send(self, *args): pytest.fail("Goal-only started a user turn")
        def steer(self, *args): pytest.fail("Goal-only steered a user turn")
    monkeypatch.setattr(delivery, "DesktopIPC", Strict)
    result = delivery.send_signals([replace(TARGET, send_prompt=False, send_goal=True)], "Unwanted prompt", manual=True)[0]
    assert result.success and state["desktop_goal"] == "active" and not state["sent"]
    from recharge_ai_task.codex_ipc import DesktopIPC
    assert not hasattr(DesktopIPC, "continue_goal")


@pytest.mark.parametrize("prompt", [False, True])
def test_manual_goal_resumes_during_active_prompt_without_competing_empty_turn(monkeypatch, prompt):
    state = install_recovery(monkeypatch, status="paused", task="active")
    result = delivery.send_signals([replace(TARGET, send_prompt=prompt, send_goal=True)], "Custom", manual=True)[0]
    assert result.success and not result.skipped and state["resumes"] == 1
    assert state["goal"] == {**GOAL, "status": "active"}
    assert state["sent"] == (["Custom"] if prompt else [])
    if not prompt:
        assert "current turn continues" in result.detail
    # An automatic signal never overrides a pause even during an active turn.
    state = install_recovery(monkeypatch, status="paused", task="active")
    result = delivery.send_signals([replace(TARGET, send_prompt=False, send_goal=True)], "", manual=False)[0]
    assert result.skipped and not state["resumes"] and not state["sent"]


def test_active_turn_can_advance_usage_during_native_goal_resume():
    class Growing(GoalServer):
        def activate_owner(self):
            super().activate_owner()
            self.goal["tokensUsed"] += 1
            self.goal["timeUsedSeconds"] += 1
    before = {**GOAL, "status": "paused"}
    server = Growing(before)
    assert controller(server).resume("chosen", before, activate=server.activate_owner, allow_paused=True)
    assert server.goal["tokenBudget"] == before["tokenBudget"]
    assert server.goal["tokensUsed"] == before["tokensUsed"] + 1


def test_manual_repairs_stale_paused_desktop_goal(monkeypatch):
    state = install_recovery(monkeypatch, status="active", snapshot_goal="paused", task="idle")
    result = delivery.recover_target(TARGET, "", manual=True, send_prompt=False)
    assert result.success and state["resumes"] == 1
    assert state["desktop_goal"] == "active" and state["sent"] == []


def test_automatic_respects_desktop_pause_even_when_database_is_active(monkeypatch):
    state = install_recovery(monkeypatch, status="active", snapshot_goal="paused", task="idle")
    result = delivery.recover_target(TARGET, "Continue")
    assert result.skipped and not state["resumes"] and not state["sent"]


def test_database_activation_without_desktop_activation_never_sends_prompt(monkeypatch):
    state = install_recovery(monkeypatch, status="paused", task="idle")
    original = delivery.DesktopIPC
    class StaleOwner(original):
        def resume_goal(self, target, expected):
            state["goal"]["status"] = "active"
    monkeypatch.setattr(delivery, "DesktopIPC", StaleOwner)
    result = delivery.recover_target(TARGET, "Do not send", manual=True)
    assert not result.success and not result.retryable
    assert not state["sent"] and not state["steered"]


def test_both_signals_steer_native_goal_turn_after_activation(monkeypatch):
    state = install_recovery(monkeypatch, status="paused", task="active")
    result = delivery.recover_target(TARGET, "User prompt", manual=True)
    assert result.success and state["resumes"] == 1
    assert state["steered"] == ["User prompt"]


def test_native_goal_and_message_allowances_count_actual_actions(monkeypatch):
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.delivery_policy import UsageLedger
    AppConfig(goal_limit=1, prompt_limit=1).save()
    state = install_recovery(monkeypatch, status="paused", task="idle")
    target = replace(TARGET, send_goal=True, send_prompt=True)
    result = delivery.send_signals([target], "Custom", manual=True)[0]
    assert result.success and state["resumes"] == 1 and state["sent"] == ["Custom"]
    usage = UsageLedger().snapshot()
    assert usage[(target.key, "goal")].used == usage[(target.key, "prompt")].used == 1
    assert delivery.send_signals([target], "Custom", manual=True)[0].skipped
    assert state["resumes"] == 1 and state["sent"] == ["Custom"]


def test_already_active_goal_uses_no_activation_allowance(monkeypatch):
    from recharge_ai_task.delivery_policy import UsageLedger
    state = install_recovery(monkeypatch, status="active", task="idle")
    target = replace(TARGET, send_goal=True, send_prompt=False)
    assert delivery.send_signals([target], "", manual=True)[0].success
    assert state["resumes"] == 0 and not UsageLedger().snapshot()


def test_skipped_protected_goal_counts_only_the_independent_message(monkeypatch):
    from recharge_ai_task.delivery_policy import UsageLedger
    state = install_recovery(monkeypatch, status="complete", task="idle")
    target = replace(TARGET, send_goal=True, send_prompt=True)
    assert delivery.send_signals([target], "Custom", manual=True)[0].success
    usage = UsageLedger().snapshot()
    assert (target.key, "goal") not in usage and usage[(target.key, "prompt")].used == 1
    assert state["resumes"] == 0 and state["sent"] == ["Custom"]


@pytest.mark.parametrize("goal_status", ["usageLimited", "error", "systemError"])
@pytest.mark.parametrize("task_status", ["systemError", "error"])
@pytest.mark.parametrize("prompt", [False, True])
def test_error_statuses_allow_native_goal_activation_and_selected_message(monkeypatch, goal_status, task_status, prompt):
    from recharge_ai_task.delivery_policy import UsageLedger
    state = install_recovery(monkeypatch, status=goal_status, task=task_status)
    target = replace(TARGET, send_goal=True, send_prompt=prompt)
    result = delivery.send_signals([target], "Continue")[0]
    assert result.success and not result.skipped
    assert state["resumes"] == 1 and state["sent"] == (["Continue"] if prompt else [])
    assert UsageLedger().usage(target.key, "goal").used == 1


@pytest.mark.parametrize("status", ["error", "systemError"])
def test_native_error_goal_is_validated_and_resumed(status):
    goal = {**GOAL, "status": status}
    server = GoalServer(goal)
    assert controller(server).get("chosen") == goal
    assert controller(server).resume("chosen", goal, activate=server.activate_owner)
    assert server.goal["status"] == "active"


@pytest.mark.parametrize("status", ["error", "systemError"])
def test_startup_includes_selected_error_goals(monkeypatch, status):
    install_recovery(monkeypatch, status=status)
    candidates, errors = goal_control.quota_stopped_targets([TARGET])
    assert candidates == {TARGET.key} and not errors


@pytest.mark.parametrize("status", ["future", "runningNew", "providerRecoverable"])
def test_unknown_goal_status_defaults_to_native_activation(monkeypatch,status):
    state=install_recovery(monkeypatch,status=status,task="futureTask")
    target=replace(TARGET,send_goal=True,send_prompt=True)
    result=delivery.send_signals([target],"Continue")[0]
    assert result.success and state["resumes"]==1 and state["sent"]==["Continue"]


def test_unknown_goal_status_is_accepted_by_native_controller():
    goal={**GOAL,"status":"future"}
    server=GoalServer(goal)
    assert controller(server).get("chosen")==goal
    assert controller(server).resume("chosen",goal,activate=server.activate_owner)


def test_unknown_post_activation_status_does_not_reject_native_acknowledgement():
    server=GoalServer()
    def activate():server.goal["status"]="newActiveState"
    assert controller(server).resume("chosen",GOAL,activate=activate)


def test_definite_pre_click_goal_failure_stays_retryable_and_not_uncertain(monkeypatch):
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.delivery_policy import UsageLedger
    from recharge_ai_task.activity import ActivityLog
    AppConfig(goal_limit=1).save()
    state=install_recovery(monkeypatch,task='error')
    def reject(self,target,expected):
        raise RuntimeError('Could not open the exact selected chat ID; no Goal action sent')
    monkeypatch.setattr(delivery.DesktopIPC,'resume_goal',reject)
    target=replace(TARGET,send_prompt=False,send_goal=True,project_name='A project')
    for _ in range(2):
        result=delivery.send_signals([target],'Continue')[0]
        assert not result.success and result.retryable and not result.uncertain
    assert state['sent']==[] and state['steered']==[]
    assert not UsageLedger().snapshot()
    events=ActivityLog().read()
    assert [e['status'] for e in events if e['action'] not in {'decision','status'}]==['attempting','failed','failed']*2
    assert all(e['project_name']=='A project' for e in events)


def test_accepted_message_can_be_followed_by_goal_only_retry(monkeypatch):
    import time
    from recharge_ai_task.config import AppConfig
    AppConfig(goal_limit=1, prompt_limit=1).save()
    state=install_recovery(monkeypatch,task='error')
    def reject(self,target,expected):
        raise RuntimeError('Could not open the exact selected chat ID; no Goal action sent')
    monkeypatch.setattr(delivery.DesktopIPC,'resume_goal',reject)
    target=replace(TARGET,send_prompt=True,send_goal=True)
    before=time.time()
    first=delivery.send_signals([target],'Continue')[0]
    assert before <= first.prompt_accepted_at <= time.time()
    assert first.action_outcomes[0].outcome.value=='temporarily_withheld'
    assert first.action_outcomes[1].outcome.value=='accepted'
    assert first.completed_actions==('prompt',)
    def activate(self,target,expected):
        state['resumes']+=1
        state['goal']['status']='active'
        state['desktop_goal']='active'
    monkeypatch.setattr(delivery.DesktopIPC,'resume_goal',activate)
    goal_only=replace(target,send_prompt=False,send_goal=True)
    retried=delivery.send_signals([goal_only],'Continue',expected_goals={target.key:GOAL})[0]
    assert retried.success and state['goal']['status']=='active'
    assert state['sent']==['Continue']


def test_acknowledged_goal_with_failed_state_read_remains_uncertain(monkeypatch):
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.delivery_policy import UsageLedger
    from recharge_ai_task.activity import ActivityLog
    AppConfig(goal_limit=1).save()
    state=install_recovery(monkeypatch,task='error')
    original=delivery.DesktopIPC.status_snapshot
    def snapshot(self,thread,owner):
        if state['resumes']:raise RuntimeError('State read failed after native activation')
        return original(self,thread,owner)
    monkeypatch.setattr(delivery.DesktopIPC,'status_snapshot',snapshot)
    target=replace(TARGET,send_prompt=False,send_goal=True)
    result=delivery.send_signals([target],'Continue')[0]
    assert not result.success and result.uncertain and not result.retryable
    assert UsageLedger().snapshot()[(target.key,'goal')].uncertain==1
    assert [e['status'] for e in ActivityLog().read() if e['action'] not in {'decision','status'}]==['attempting','accepted','uncertain','uncertain']
    assert state['sent']==[]


def test_watch_retries_navigation_failure_with_unused_goal_allowance(monkeypatch):
    from recharge_ai_task import watch
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.quota import Quota,RateWindow
    from recharge_ai_task.activity import ActivityLog
    AppConfig(goal_limit=1).save()
    monkeypatch.setenv('CODEX_HOME', '/profile')
    state=install_recovery(monkeypatch,task='error')
    def reject(self,target,expected):
        raise RuntimeError('Could not open the exact selected chat ID; no Goal action sent')
    monkeypatch.setattr(delivery.DesktopIPC,'resume_goal',reject)
    blocked=Quota('test',RateWindow(100,300,1000),None,True)
    ready=Quota('test',RateWindow(0,300,2000),None,False)
    quotas=iter([blocked,ready,ready])
    monkeypatch.setattr(watch,'discover_codex',lambda _:'offline')
    monkeypatch.setattr(watch,'fetch_quota',lambda _:next(quotas))
    waits=[]
    class Stop:
        def is_set(self):return len(waits)>=3
        def wait(self,seconds):waits.append(seconds)
    target=replace(TARGET,send_prompt=False,send_goal=True,project_name='A project')
    worker=watch.WatchState()
    watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(target,),grace_seconds=0,state=worker),Stop())
    assert target.key not in worker.delivered and worker.pending
    assert worker.progress['phase']=='retry_pending' and worker.progress['pending_goals']==1
    assert [e['status'] for e in ActivityLog().read() if e['action']=='goal']==['attempting','failed']*2
    assert state['sent']==[]


def test_uncertain_goal_still_steers_message_into_active_turn(monkeypatch):
    from recharge_ai_task.delivery_policy import Usage, UsageLedger
    state = install_recovery(monkeypatch, status='paused', task='active')
    original = delivery.DesktopIPC.status_snapshot
    calls = []
    def snapshot(self, thread, owner):
        calls.append('snapshot')
        if len(calls) == 2:
            raise RuntimeError('Read failed after activation')
        return original(self, thread, owner)
    monkeypatch.setattr(delivery.DesktopIPC, 'status_snapshot', snapshot)
    target = replace(TARGET, send_goal=True, send_prompt=True)
    result = delivery.send_signals([target], 'Continue', manual=True)[0]
    assert not result.success and result.uncertain and not result.retryable
    assert state['resumes'] == 1 and state['steered'] == ['Continue']
    assert result.completed_actions == ('prompt',)
    assert UsageLedger().usage(target.key, 'goal') == Usage(1, 1)
    assert UsageLedger().usage(target.key, 'prompt') == Usage(1, 0)


@pytest.mark.parametrize('initial_task,task_after_navigation', [('active','active'),('active','idle'),('idle','idle')])
def test_goal_only_manual_recovery_handles_pause_stop_race_without_touching_turn(monkeypatch,initial_task,task_after_navigation):
    state=install_recovery(monkeypatch,status='paused',task=initial_task)
    original=delivery.DesktopIPC
    snapshots=[]
    class Desktop(original):
        def status_snapshot(self,thread,owner):
            snapshots.append(True)
            task=initial_task if len(snapshots)==1 else task_after_navigation
            return {'task':{'type':task},'goal':state['desktop_goal']}
        def resume_goal(self,target,expected):
            # A delayed pause can finish stopping the turn during navigation.
            super().resume_goal(target,expected)
        def send(self,*args):pytest.fail('Goal-only recovery started a new prompt turn')
        def steer(self,*args):pytest.fail('Goal-only recovery steered the existing turn')
    monkeypatch.setattr(delivery,'DesktopIPC',Desktop)
    result=delivery.recover_target(TARGET,'',manual=True,send_prompt=False)
    assert result.success and state['resumes']==1
    assert state['goal']['status']=='active' and len(snapshots)==2
    assert state['goal']['tokenBudget']==GOAL['tokenBudget']


def test_watcher_continues_goal_after_focus_failure_and_one_accepted_message(monkeypatch):
    from recharge_ai_task import watch
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.delivery_policy import UsageLedger
    from recharge_ai_task.quota import Quota, RateWindow

    AppConfig(goal_limit=1, prompt_limit=1).save()
    native = install_recovery(monkeypatch, task='systemError')
    attempted = []
    def resume(self, target, expected):
        attempted.append(deepcopy(expected))
        if len(attempted) == 1:
            raise RuntimeError('Focus lost before Goal activation; no Goal action sent')
        native['resumes'] += 1
        native['goal']['status'] = 'active'
        native['desktop_goal'] = 'active'
    monkeypatch.setattr(delivery.DesktopIPC, 'resume_goal', resume)
    monkeypatch.setattr(watch, 'discover_codex', lambda _: 'fixture')
    monkeypatch.setattr(watch, 'fetch_quota', lambda *args, **kwargs:
        Quota('fixture', RateWindow(0, 300, 100), None, False))
    now = [100.0]
    monkeypatch.setattr(watch.time, 'time', lambda: now[0])
    target = replace(TARGET, send_prompt=True, send_goal=True)
    state = watch.WatchState(startup_checked=True, pending=True, seen_resets={(300, 100)})
    waits = []
    class Stop:
        def is_set(self): return len(waits) >= 2
        def wait(self, seconds):
            waits.append(seconds)
            if len(waits) == 1:
                assert state.completed_actions[target.key] == ['prompt']
                assert state.goal_continuations[target.key]['next_at'] == 105.0
                assert native['sent'] == ['Continue']
            now[0] += seconds
    config = watch.WatchConfig(desktop_targets=(target,), state=state, poll_seconds=60,
                               profile='/profile', continue_prompt='Continue')
    assert watch.run_desktop_watch(config, Stop()) == 0
    assert waits[0] == 5
    assert len(attempted) == 2
    for goal in attempted:
        assert all(goal.get(field) == GOAL.get(field) for field in goal_control.GOAL_IDENTITY_FIELDS)
    assert native['resumes'] == 1 and native['sent'] == ['Continue']
    assert state.completed_actions[target.key] == ['goal', 'prompt']
    assert state.goal_continuations[target.key]['state'] == 'satisfied'
    assert UsageLedger().usage(target.key, 'goal').used == 1
    assert UsageLedger().usage(target.key, 'prompt').used == 1


@pytest.mark.parametrize('live_task,expected_messages', [('idle', ['Continue']), ('active', []), ('waitingOnApproval', [])])
def test_watcher_defers_stale_codex_thread_status_to_native_check(monkeypatch, live_task, expected_messages):
    from recharge_ai_task import watch
    from recharge_ai_task.quota import Quota, RateWindow
    native = install_recovery(monkeypatch, task=live_task)
    reads = []
    original_snapshot = delivery.DesktopIPC.status_snapshot
    def snapshot(*args):
        reads.append(1)
        return original_snapshot(*args)
    monkeypatch.setattr(delivery.DesktopIPC, 'status_snapshot', snapshot)
    target = replace(TARGET, task_status='Running', send_prompt=True, send_goal=False)
    monkeypatch.setattr(watch, 'discover_codex', lambda _: 'fixture')
    monkeypatch.setattr(watch, 'fetch_quota', lambda *args, **kwargs:
        Quota('fixture', RateWindow(0, 300, 100), None, False))
    class Stop:
        def __init__(self): self.done = False
        def is_set(self): return self.done
        def wait(self, _): self.done = True
    state = watch.WatchState(startup_checked=True, pending=True, seen_resets={(300, 100)})
    config = watch.WatchConfig(desktop_targets=(target,), state=state, continue_prompt='Continue', profile='/profile')
    assert watch.run_desktop_watch(config, Stop()) == 0
    assert reads
    assert native['sent'] == expected_messages
    assert not native['steered']
