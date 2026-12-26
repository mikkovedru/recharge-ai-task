"""Tests for per-chat follow-up queues, Codex native queue push, and status watching."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
import time

import pytest

from recharge_ai_task import followup_queue as fq
from recharge_ai_task import target_delivery
from recharge_ai_task.activity import ActivityLog, display_event
from recharge_ai_task.codex_ipc import DeliveryUncertain
from recharge_ai_task.config import AppConfig
from recharge_ai_task.pty_backend import StopEvent
from recharge_ai_task.quota import Quota, RateWindow
from recharge_ai_task.targets import Target
from recharge_ai_task.tray_control import watch_settings
from recharge_ai_task.watch import WatchConfig, run_desktop_watch


def _codex_target(tmp_path: Path, tid: str = "t-1", **extra) -> Target:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    ipc = home / "ipc" / "ipc.sock"
    ipc.parent.mkdir(exist_ok=True)
    defaults = dict(
        instance=str(home),
        endpoint=str(ipc),
        cwd=str(tmp_path),
        provider="codex",
        project_name="Demo",
        send_prompt=False,
        send_goal=False,
    )
    defaults.update(extra)
    return Target("thread", tid, "Codex Chat", **defaults)


def _session_target(tmp_path: Path, provider: str, sid: str = "11111111-1111-4111-8111-111111111111", **extra) -> Target:
    home = tmp_path / f"{provider}-home"
    home.mkdir(exist_ok=True)
    endpoint = home / f"{sid}.db"
    endpoint.write_text("transcript", encoding="utf-8")
    old = time.time() - 60
    os.utime(endpoint, (old, old))
    defaults = dict(
        instance=str(home),
        endpoint=str(endpoint),
        cwd=str(tmp_path),
        provider=provider,
        project_name="Demo",
        task_status="Idle",
        goal_status="No goal" if provider == "antigravity" else "Unavailable",
        send_prompt=False,
        send_goal=False,
    )
    defaults.update(extra)
    return Target("session", sid, f"{provider.title()} Chat", **defaults)


def test_provider_capability_matrix(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    agy = _session_target(tmp_path, "antigravity")
    claude = _session_target(tmp_path, "claude")
    muse = _session_target(tmp_path, "muse")
    win = Target("window", "101", "Window", provider="antigravity")
    gemini = Target("session", "g-1", "Gemini", provider="gemini")
    claude_new = Target("new_chat", "n-1", "New Claude", provider="claude")
    codex_new = Target("new_chat", "n-2", "New Codex", provider="codex")

    cap_codex = fq.provider_queue_capability(codex)
    assert cap_codex.supported and cap_codex.native_messages and not cap_codex.native_goals and cap_codex.supports_goal
    cap_agy = fq.provider_queue_capability(agy)
    assert cap_agy.supported and not cap_agy.native_messages and cap_agy.supports_goal
    cap_claude = fq.provider_queue_capability(claude)
    assert cap_claude.supported and not cap_claude.native_messages and not cap_claude.supports_goal
    cap_muse = fq.provider_queue_capability(muse)
    assert cap_muse.supported and not cap_muse.native_messages and not cap_muse.supports_goal
    assert not fq.provider_queue_capability(win).supported
    cap_gemini = fq.provider_queue_capability(gemini)
    assert cap_gemini.supported and not cap_gemini.native_messages and not cap_gemini.supports_goal
    assert not fq.provider_queue_capability(claude_new).supported
    assert fq.provider_queue_capability(codex_new).supported


def test_crud_ordering_validation_and_crash_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    claude = _session_target(tmp_path, "claude")
    win = Target("window", "42", "Win", provider="codex")

    with pytest.raises(ValueError, match="Window targets"):
        fq.add_followup(win, text="Hello")
    with pytest.raises(ValueError, match="cannot be empty"):
        fq.add_followup(codex, text="   ")
    with pytest.raises(ValueError, match="NUL"):
        fq.add_followup(codex, text="a\0b")
    with pytest.raises(ValueError, match="queued Goals"):
        fq.add_followup(claude, kind="goal", text="Finish tests")

    # Auto delivery mode picks native for Codex after-turn messages and watched for goals/after_goal/other providers.
    a = fq.add_followup(codex, kind="message", text="First", trigger="after_turn", delivery_mode="auto")
    b = fq.add_followup(codex, kind="goal", text="Second goal", trigger="after_goal", delivery_mode="auto")
    c = fq.add_followup(codex, kind="message", text="Third", trigger="after_turn", delivery_mode="watched")
    assert a.delivery_mode == "native"
    assert b.delivery_mode == "watched"
    assert c.delivery_mode == "watched"
    assert fq.pending_counts() == {codex.key: 3}

    # Reorder: move c up past b.
    assert fq.move_followup(c.id, -1)
    assert [i.id for i in fq.list_followups(codex.key)] == [a.id, c.id, b.id]
    assert not fq.move_followup(a.id, -1)

    # Update text and trigger (switching to after_goal downgrades native -> watched).
    updated = fq.update_followup(a.id, codex, text="First edited", trigger="after_goal", delivery_mode="native")
    assert updated.text == "First edited"
    assert updated.trigger == "after_goal"
    assert updated.delivery_mode == "watched"

    # Simulate dead worker crash mid-dispatch -> automatically transitions to uncertain.
    claimed = fq._claim_item(a.id)
    assert claimed is not None and claimed.status == "dispatching"
    with pytest.raises(RuntimeError, match="currently being sent"):
        fq.delete_followup(a.id)
    monkeypatch.setattr("recharge_ai_task.delivery_policy.UsageLedger._owner_alive", staticmethod(lambda _pid, _created_at=None: False))
    recovered = fq.get_followup(a.id)
    assert recovered is not None and recovered.status == "uncertain"
    assert "Worker stopped" in recovered.detail

    # Requeue uncertain item after inspection, then delete & clear_finished.
    requeued = fq.requeue_followup(a.id)
    assert requeued.status == "queued"
    fq._finish_item(b.id, status="sent", detail="Done", dispatched=True)
    assert fq.clear_finished(codex.key) == 1
    assert [i.id for i in fq.list_followups(codex.key)] == [a.id, c.id]
    assert fq.delete_followup(c.id)
    assert [i.id for i in fq.list_followups(codex.key)] == [a.id]


def test_codex_native_queue_push_reconcile_and_idle_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda _t: True)

    live_state = {"task": {"type": "idle"}, "goal": None, "goal_current": False, "owner": "desktop-1"}
    native_queue: list[dict] = []
    sent_messages: list[str] = []

    class FakeGoals:
        def __init__(self, _home, *, experimental=False):
            self.experimental = experimental
            self.server = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, _tid):
            return None

        def call(self, method, params):
            if method == "thread/queue/add":
                assert self.experimental is True
                sub_id = f"sub-{len(native_queue) + 1}"
                entry = {"id": sub_id, "clientUserMessageId": params["clientUserMessageId"], "input": params["input"]}
                native_queue.append(entry)
                return {"queuedSubmission": entry}
            if method == "thread/queue/list":
                return {"data": list(native_queue)}
            raise AssertionError(f"Unexpected RPC {method}")

    monkeypatch.setattr("recharge_ai_task.goal_control.NativeGoals", FakeGoals)
    monkeypatch.setattr(fq, "_codex_live_state", lambda _t: dict(live_state))
    monkeypatch.setattr(target_delivery, "_send_thread", lambda t, text, **kw: (sent_messages.append(text), t)[1])

    m1 = fq.add_followup(codex, kind="message", text="Native msg 1", trigger="after_turn")
    m2 = fq.add_followup(codex, kind="message", text="Native msg 2", trigger="after_turn")
    m3 = fq.add_followup(codex, kind="message", text="Watched msg 3", trigger="after_turn", delivery_mode="watched")

    # Guard: pushing natively while Codex is idle is refused when require_active=True.
    guarded = fq.push_codex_native_queue(codex, m1, source="manual", require_active=True)
    assert guarded.status == "skipped"
    assert "idle" in guarded.detail.lower()
    assert not native_queue

    # While Codex is actively running, process_followups pushes consecutive native head items (#1, #2)
    # and stops before #3 (watched).
    live_state["task"] = {"type": "active"}
    outcomes = fq.process_followups([codex], cooldown_seconds=0)
    assert [o.status for o in outcomes] == ["native_queued", "native_queued"]
    assert len(native_queue) == 2
    assert fq.get_followup(m1.id).status == "native_queued"
    assert fq.get_followup(m2.id).status == "native_queued"
    assert fq.get_followup(m3.id).status == "queued"

    # Once chat goes idle, if native items are STILL in thread/queue/list, #3 MUST wait.
    live_state["task"] = {"type": "idle"}
    assert fq.process_followups([codex], cooldown_seconds=0) == []
    assert not sent_messages

    # Once Codex drains both native items and chat is idle, #1 & #2 become 'sent' and #3 dispatches!
    native_queue.clear()
    outcomes = fq.process_followups([codex], cooldown_seconds=0)
    assert len(outcomes) == 1 and outcomes[0].status == "sent" and outcomes[0].item.id == m3.id
    assert sent_messages == ["Watched msg 3"]
    assert fq.get_followup(m1.id).status == "sent"
    assert fq.get_followup(m2.id).status == "sent"
    assert fq.get_followup(m3.id).status == "sent"


def test_codex_native_queue_fallback_and_idle_chained_push(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda _t: True)

    class UnsupportedGoals:
        def __init__(self, _home, *, experimental=False):
            self.server = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def call(self, method, _params):
            raise RuntimeError(f"Method not found: {method}")

    monkeypatch.setattr("recharge_ai_task.goal_control.NativeGoals", UnsupportedGoals)
    monkeypatch.setattr(fq, "_codex_live_state", lambda _t: {"task": {"type": "active"}, "goal": None, "goal_current": False})
    item = fq.add_followup(codex, kind="message", text="Fallback msg", trigger="after_turn")
    assert item.delivery_mode == "native"

    outcome = fq.push_codex_native_queue(codex, item, source="automatic", require_active=True)
    assert outcome.status == "fallback"
    saved = fq.get_followup(item.id)
    assert saved.status == "queued" and saved.delivery_mode == "watched"

    # Idle Codex chat with two native messages sends #1 via _send_thread and immediately pushes #2 natively!
    fq.delete_followup(item.id)
    pushed: list[str] = []
    sent: list[str] = []

    class WorkingGoals:
        def __init__(self, _home, *, experimental=False):
            self.server = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, _tid):
            return None

        def call(self, method, params):
            if method == "thread/queue/add":
                text = params["input"][0]["text"]
                pushed.append(text)
                return {"queuedSubmission": {"id": "sub-next"}}
            return {"data": []}

    monkeypatch.setattr("recharge_ai_task.goal_control.NativeGoals", WorkingGoals)
    monkeypatch.setattr(fq, "_codex_live_state", lambda _t: {"task": {"type": "idle"}, "goal": None, "goal_current": False})
    monkeypatch.setattr(target_delivery, "_send_thread", lambda t, text, **kw: (sent.append(text), t)[1])

    first = fq.add_followup(codex, text="Idle first")
    second = fq.add_followup(codex, text="Chained second")
    outcomes = fq.process_followups([codex], cooldown_seconds=0)
    assert sent == ["Idle first"]
    assert pushed == ["Chained second"]
    assert [o.status for o in outcomes] == ["sent", "native_queued"]
    assert fq.get_followup(first.id).status == "sent"
    assert fq.get_followup(second.id).status == "native_queued"


def test_codex_followup_goal_sets_and_activates_after_completed_goal(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda _t: True)

    stored_goal = {"threadId": codex.id, "objective": "Old objective", "status": "active", "createdAt": 1, "tokenBudget": None, "tokensUsed": 0, "timeUsedSeconds": 0}
    live_state = {"task": {"type": "idle"}, "goal": "active", "goal_current": True}
    activated = []

    class GoalServer:
        def __init__(self, _home, *, experimental=False):
            self.server = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, _tid):
            return dict(stored_goal)

        def call(self, method, params):
            assert method == "thread/goal/set"
            stored_goal.update(objective=params["objective"], status=params["status"], createdAt=2)
            return {"goal": dict(stored_goal)}

    def fake_recover(target, text, *, manual=False, require_goal=False, send_prompt=True, **_kw):
        assert manual and require_goal and not send_prompt
        activated.append(stored_goal["objective"])
        stored_goal["status"] = "active"
        return target_delivery.DeliveryResult(target, True, "Native goal activation verified")

    monkeypatch.setattr("recharge_ai_task.goal_control.NativeGoals", GoalServer)
    monkeypatch.setattr(fq, "_codex_live_state", lambda _t: dict(live_state))
    monkeypatch.setattr(target_delivery, "recover_target", fake_recover)

    g = fq.add_followup(codex, kind="goal", text="New follow-up goal", trigger="after_goal")
    # While existing goal is still active, follow-up goal waits.
    assert fq.process_followups([codex], cooldown_seconds=0) == []
    assert not activated

    # Once old goal completes, follow-up goal sets paused objective and activates it!
    stored_goal["status"] = "complete"
    live_state.update(goal="complete", goal_current=False)
    outcomes = fq.process_followups([codex], cooldown_seconds=0)
    assert len(outcomes) == 1 and outcomes[0].status == "sent"
    assert activated == ["New follow-up goal"]
    assert fq.get_followup(g.id).status == "sent"


def test_antigravity_and_claude_watched_dispatch_cooldown_and_error_logging(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda _t: True)

    agy = _session_target(tmp_path, "antigravity", task_status="Running", goal_status="Active")
    current_agy = {"target": agy}
    sent_calls = []

    monkeypatch.setattr("recharge_ai_task.session_catalog.validate_session", lambda t: current_agy["target"] if t.provider == "antigravity" else t)
    monkeypatch.setattr("recharge_ai_task.session_delivery.active_session", lambda _t: False)

    def fake_continue(target, msg, *, manual=False, **_kw):
        assert manual is True
        sent_calls.append((target.provider, msg))
        return f"{target.provider} accepted"

    monkeypatch.setattr("recharge_ai_task.session_delivery.continue_session", fake_continue)

    g1 = fq.add_followup(agy, kind="goal", text="Audit docs", trigger="after_goal")
    m2 = fq.add_followup(agy, kind="message", text="Summarize audit", trigger="after_turn")

    # Still running + active goal -> waits.
    assert fq.process_followups([agy], cooldown_seconds=10) == []
    # Idle but goal still paused -> kind="goal" waits for Complete/No goal.
    current_agy["target"] = replace(agy, task_status="Idle", goal_status="Paused")
    assert fq.process_followups([agy], cooldown_seconds=10) == []
    # Goal completed & idle -> dispatches g1 with /goal prefix.
    current_agy["target"] = replace(agy, task_status="Idle", goal_status="Complete")
    outcomes = fq.process_followups([agy], cooldown_seconds=10)
    assert len(outcomes) == 1 and outcomes[0].status == "sent"
    assert sent_calls == [("antigravity", "/goal Audit docs")]
    # Cooldown prevents m2 from firing immediately after g1.
    assert fq.process_followups([agy], cooldown_seconds=60) == []
    # Once cooldown passes, m2 dispatches.
    outcomes2 = fq.process_followups([agy], cooldown_seconds=0)
    assert len(outcomes2) == 1 and outcomes2[0].status == "sent"
    assert sent_calls[-1] == ("antigravity", "Summarize audit")

    # Claude: error & DeliveryUncertain both log red error entries and block subsequent items (strict FIFO).
    claude = _session_target(tmp_path, "claude")
    c1 = fq.add_followup(claude, text="Step 1")
    c2 = fq.add_followup(claude, text="Step 2")

    def fail_uncertain(_t, _msg, **_kw):
        raise DeliveryUncertain("Unconfirmed delivery")

    monkeypatch.setattr("recharge_ai_task.session_delivery.continue_session", fail_uncertain)
    res = fq.process_followups([claude], cooldown_seconds=0, settle_seconds=0)
    assert len(res) == 1 and res[0].status == "uncertain"
    assert fq.get_followup(c1.id).status == "uncertain"
    # Strict FIFO: c2 MUST NOT dispatch while c1 is uncertain!
    assert fq.process_followups([claude], cooldown_seconds=0, settle_seconds=0) == []
    assert fq.get_followup(c2.id).status == "queued"

    events = ActivityLog().read()
    uncertain_events = [e for e in events if e["action"] == "followup_prompt" and e["status"] == "uncertain"]
    assert uncertain_events
    text, level = display_event(uncertain_events[-1])
    assert level == "error"
    assert "Queued message: uncertain" in text


def test_watch_monitors_followup_only_target_and_respects_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda _t: True)

    muse = _session_target(tmp_path, "muse")
    cfg = AppConfig(desktop_targets=[muse.to_dict()], recipient_keys=[muse.key], mode="desktop")
    cfg.save()
    assert cfg.targets() == []

    item = fq.add_followup(muse, text="Run after idle")
    assert [t.key for t in cfg.monitored_targets()] == [muse.key]
    assert watch_settings(cfg)["targets"] == [[muse.key, False, False]]

    stop = StopEvent()
    calls = []
    quota_seq = [
        Quota("Muse", RateWindow(100, 300, int(time.time()) + 600), None, rate_limit_reached=True),
        Quota("Muse", RateWindow(20, 300, int(time.time()) + 600), None, rate_limit_reached=False),
    ]
    poll_idx = {"n": 0}

    def fake_quota(_path=None):
        q = quota_seq[min(poll_idx["n"], len(quota_seq) - 1)]
        poll_idx["n"] += 1
        return q

    monkeypatch.setattr("recharge_ai_task.muse.fetch_muse_quota", fake_quota)
    monkeypatch.setattr("recharge_ai_task.session_catalog.validate_session", lambda t: t)
    monkeypatch.setattr("recharge_ai_task.session_delivery.active_session", lambda _t: False)

    def fake_continue(_target, msg, **_kw):
        calls.append(msg)
        stop.set()
        return "Muse accepted"

    monkeypatch.setattr("recharge_ai_task.session_delivery.continue_session", fake_continue)
    monkeypatch.setattr(stop, "wait", lambda _s: poll_idx["n"] >= 3 and stop.set())

    code = run_desktop_watch(
        WatchConfig(
            provider="muse",
            poll_seconds=1,
            grace_seconds=0,
            desktop_targets=(muse,),
            settings_provider=AppConfig.load,
        ),
        stop=stop,
    )
    assert code == 0
    assert calls == ["Run after idle"]
    assert fq.get_followup(item.id).status == "sent"


def test_watch_primary_prompt_immediately_pushes_codex_native_followup_but_goal_resume_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr("recharge_ai_task.session_catalog.quota_profile_matches", lambda _t: True)

    prompt_chat = _codex_target(tmp_path, tid="t-prompt", send_prompt=True, send_goal=False, goal_status="No goal")
    goal_chat = _codex_target(tmp_path, tid="t-goal", send_prompt=True, send_goal=True, goal_status="Stopped by quota")
    cfg = AppConfig(
        desktop_targets=[prompt_chat.to_dict(), goal_chat.to_dict()],
        recipient_keys=[prompt_chat.key, goal_chat.key],
        mode="desktop",
    )
    cfg.save()

    p_fu = fq.add_followup(prompt_chat, text="Immediate native follow-up")
    g_fu = fq.add_followup(goal_chat, text="Wait until goal finishes")

    pushed = []

    class FakeGoals:
        def __init__(self, _home, *, experimental=False):
            self.server = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def call(self, method, params):
            if method == "thread/queue/add":
                pushed.append((params["threadId"], params["input"][0]["text"]))
                return {"queuedSubmission": {"id": f"sub-{len(pushed)}"}}
            return {"data": []}

    monkeypatch.setattr("recharge_ai_task.goal_control.NativeGoals", FakeGoals)
    monkeypatch.setattr("recharge_ai_task.watch.discover_codex", lambda _p=None: "codex")
    quotas = [
        Quota("Codex", RateWindow(100, 300, int(time.time()) + 600), None, rate_limit_reached=True),
        Quota("Codex", RateWindow(10, 300, int(time.time()) + 600), None, rate_limit_reached=False),
    ]
    step = {"i": 0}

    def fake_fetch(_codex):
        q = quotas[min(step["i"], len(quotas) - 1)]
        step["i"] += 1
        return q

    monkeypatch.setattr("recharge_ai_task.watch.fetch_quota", fake_fetch)

    def fake_send_signals(targets, _text, **_kw):
        t = targets[0]
        if t.id == "t-prompt":
            return [target_delivery.DeliveryResult(t, True, "Accepted", completed_actions=("prompt",))]
        return [target_delivery.DeliveryResult(replace(t, goal_status="Active"), True, "Goal resumed", completed_actions=("goal", "prompt"))]

    monkeypatch.setattr("recharge_ai_task.watch.send_signals", fake_send_signals)
    stop = StopEvent()
    monkeypatch.setattr(stop, "wait", lambda _s: step["i"] >= 2 and stop.set())

    code = run_desktop_watch(
        WatchConfig(
            provider="codex",
            poll_seconds=1,
            grace_seconds=0,
            desktop_targets=(prompt_chat, goal_chat),
            settings_provider=AppConfig.load,
        ),
        stop=stop,
    )
    assert code == 0
    assert pushed == [("t-prompt", "Immediate native follow-up")]
    assert fq.get_followup(p_fu.id).status == "native_queued"
    assert fq.get_followup(g_fu.id).status == "queued"


def test_delete_followup_refuses_native_queued_and_preserves_row(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    item = fq.add_followup(codex, text="Already in Codex")
    fq._finish_item(item.id, status="native_queued", native_id="sub-1", detail="Queued natively in Codex (sub-1)")

    assert fq.delete_followup(item.id) is False
    preserved = fq.get_followup(item.id)
    assert preserved is not None
    assert preserved.status == "native_queued"
    assert preserved.native_id == "sub-1"


def test_delete_followup_refuses_uncertain_and_preserves_row(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    item = fq.add_followup(codex, text="Uncertain delivery")
    fq._finish_item(item.id, status="uncertain", detail="Inspect chat before retrying")

    assert fq.delete_followup(item.id) is False
    preserved = fq.get_followup(item.id)
    assert preserved is not None
    assert preserved.status == "uncertain"


def test_stop_tracking_followup_and_allow_stop_tracking_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    native_a = fq.add_followup(codex, text="Native A")
    native_b = fq.add_followup(codex, text="Native B")
    uncertain_a = fq.add_followup(codex, text="Uncertain A")
    uncertain_b = fq.add_followup(codex, text="Uncertain B")
    dispatching = fq.add_followup(codex, text="In flight")
    queued = fq.add_followup(codex, text="Still queued")
    sent = fq.add_followup(codex, text="Already sent")
    failed = fq.add_followup(codex, text="Failed item")

    fq._finish_item(native_a.id, status="native_queued", native_id="sub-a")
    fq._finish_item(native_b.id, status="native_queued", native_id="sub-b")
    fq._finish_item(uncertain_a.id, status="uncertain", detail="Uncertain A")
    fq._finish_item(uncertain_b.id, status="uncertain", detail="Uncertain B")
    fq._finish_item(sent.id, status="sent", detail="Done", dispatched=True)
    fq._finish_item(failed.id, status="failed", detail="Err")
    claimed = fq._claim_item(dispatching.id)
    assert claimed is not None and claimed.status == "dispatching"

    assert fq.stop_tracking_followup("missing-id") is False
    assert fq.stop_tracking_followup(dispatching.id) is False
    assert fq.stop_tracking_followup(queued.id) is False
    assert fq.stop_tracking_followup(sent.id) is False
    assert fq.stop_tracking_followup(failed.id) is False
    with pytest.raises(RuntimeError, match="currently being sent"):
        fq.delete_followup(dispatching.id, allow_stop_tracking=True)
    assert fq.get_followup(dispatching.id) is not None

    assert fq.stop_tracking_followup(native_a.id) is True
    assert fq.get_followup(native_a.id) is None
    assert fq.stop_tracking_followup(uncertain_a.id) is True
    assert fq.get_followup(uncertain_a.id) is None

    assert fq.delete_followup(native_b.id, allow_stop_tracking=True) is True
    assert fq.get_followup(native_b.id) is None
    assert fq.delete_followup(uncertain_b.id, allow_stop_tracking=True) is True
    assert fq.get_followup(uncertain_b.id) is None


def test_delete_followup_still_deletes_queued_and_finished_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    queued = fq.add_followup(codex, text="Queued")
    sent = fq.add_followup(codex, text="Sent")
    failed = fq.add_followup(codex, text="Failed")
    fq._finish_item(sent.id, status="sent", detail="Done", dispatched=True)
    fq._finish_item(failed.id, status="failed", detail="Err")

    assert fq.delete_followup(queued.id) is True
    assert fq.delete_followup(sent.id) is True
    assert fq.delete_followup(failed.id) is True
    assert fq.list_followups(codex.key) == []


def test_clear_finished_preserves_native_queued_and_uncertain(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    queued = fq.add_followup(codex, text="Queued")
    native = fq.add_followup(codex, text="In Codex")
    uncertain = fq.add_followup(codex, text="Uncertain")
    dispatching = fq.add_followup(codex, text="Dispatching")
    sent = fq.add_followup(codex, text="Sent")
    failed = fq.add_followup(codex, text="Failed")

    fq._finish_item(native.id, status="native_queued", native_id="sub-1")
    fq._finish_item(uncertain.id, status="uncertain", detail="Check chat")
    fq._finish_item(sent.id, status="sent", detail="Done", dispatched=True)
    fq._finish_item(failed.id, status="failed", detail="Err")
    assert fq._claim_item(dispatching.id) is not None

    assert fq.clear_finished(codex.key) == 2
    remaining = {i.id for i in fq.list_followups(codex.key)}
    assert remaining == {queued.id, native.id, uncertain.id, dispatching.id}


def test_recycled_pid_recovers_dispatching_followup_while_matching_identity_stays_live(tmp_path, monkeypatch):
    import sqlite3
    from recharge_ai_task.delivery_policy import process_create_time

    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    codex = _codex_target(tmp_path)
    item = fq.add_followup(codex, text="In flight")
    actual = process_create_time(os.getpid())
    assert actual is not None

    claimed = fq._claim_item(item.id)
    assert claimed is not None
    assert claimed.owner_pid == os.getpid()
    assert claimed.owner_created_at == pytest.approx(actual)

    live = fq.get_followup(item.id)
    assert live is not None and live.status == "dispatching"

    with sqlite3.connect(fq._db_path()) as db:
        db.execute(
            "UPDATE followups SET owner_pid=?, owner_created_at=? WHERE id=?",
            (os.getpid(), actual - 3600.0, item.id),
        )

    recovered = fq.get_followup(item.id)
    assert recovered is not None
    assert recovered.status == "uncertain"
    assert recovered.owner_pid is None
    assert recovered.owner_created_at is None
    assert "Worker stopped" in recovered.detail


def test_legacy_followups_schema_migrates_and_honors_null_owner_created_at(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    db_path = fq._db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as db:
        db.execute("""CREATE TABLE followups (
            id TEXT PRIMARY KEY,
            target_key TEXT NOT NULL,
            provider TEXT NOT NULL,
            kind TEXT NOT NULL,
            trigger TEXT NOT NULL,
            text TEXT NOT NULL,
            delivery_mode TEXT NOT NULL,
            position INTEGER NOT NULL,
            status TEXT NOT NULL,
            native_id TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            dispatched_at REAL,
            owner_pid INTEGER
        )""")
        db.execute(
            "INSERT INTO followups VALUES ('legacy-1','thread:t1','codex','message','after_turn','Hi','watched',0,'dispatching','','',1.0,1.0,NULL,?)",
            (os.getpid(),),
        )

    item = fq.get_followup("legacy-1")
    assert item is not None
    assert item.status == "dispatching"
    assert item.owner_pid == os.getpid()
    assert item.owner_created_at is None



def test_removing_target_queue_clears_only_its_unfinished_items(tmp_path):
    from recharge_ai_task.followup_store import clear_target_queue
    first=_codex_target(tmp_path,'remove-first')
    other=_codex_target(tmp_path,'keep-other')
    queued=fq.add_followup(first,text='Remove queued')
    failed=fq.add_followup(first,text='Remove failed')
    sent=fq.add_followup(first,text='Keep sent history')
    untouched=fq.add_followup(other,text='Keep another queue')
    fq._finish_item(failed.id,status='failed',detail='fixture')
    fq._finish_item(sent.id,status='sent',detail='fixture',dispatched=True)
    assert clear_target_queue(first.key)==2
    assert fq.get_followup(queued.id) is None and fq.get_followup(failed.id) is None
    assert fq.get_followup(sent.id).status=='sent'
    assert fq.get_followup(untouched.id).text=='Keep another queue'


def test_removing_target_queue_never_partially_deletes_live_dispatch(tmp_path):
    from recharge_ai_task.followup_store import clear_target_queue
    target=_codex_target(tmp_path,'sending')
    queued=fq.add_followup(target,text='Still queued')
    sending=fq.add_followup(target,text='Being sent')
    assert fq._claim_item(sending.id) is not None
    with pytest.raises(RuntimeError,match='currently being sent'):
        clear_target_queue(target.key,allow_stop_tracking=True)
    assert fq.get_followup(queued.id) is not None and fq.get_followup(sending.id).status=='dispatching'


@pytest.mark.parametrize('status',['native_queued','uncertain'])
def test_removing_target_queue_requires_confirmation_for_submitted_or_uncertain_items(tmp_path,status):
    from recharge_ai_task.followup_store import clear_target_queue
    target=_codex_target(tmp_path,'submitted')
    item=fq.add_followup(target,text='Submitted or unconfirmed')
    fq._finish_item(item.id,status=status,detail='fixture')
    with pytest.raises(RuntimeError,match='confirmation'):
        clear_target_queue(target.key)
    assert fq.get_followup(item.id) is not None
    assert clear_target_queue(target.key,allow_stop_tracking=True)==1
    assert fq.get_followup(item.id) is None
