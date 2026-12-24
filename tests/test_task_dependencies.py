"""Tests for follow-up task dependencies and conditional workflows (Review item 8.2)."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from recharge_ai_task import followup_queue
from recharge_ai_task.config import AppConfig
from recharge_ai_task.scheduler import (
    DependencyKind,
    StepCondition,
    TaskLifecycleState,
    collect_scheduled_tasks,
    detect_dependency_cycle,
    evaluate_condition,
    evaluate_conditions,
)
from recharge_ai_task.storage import SCHEMA_VERSION, open_recharge_db
from recharge_ai_task.targets import Target


def _codex_target(tid: str = "thread-dep", *, task_status: str = "Idle") -> Target:
    return Target(
        kind="thread",
        id=tid,
        title=f"Codex {tid}",
        provider="codex",
        cwd="/tmp/repo",
        instance="/tmp/codex-home",
        endpoint="/tmp/codex-home/ipc.sock",
        task_status=task_status,
    )


def test_schema_v6_adds_conditions_json_column(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    with closing(open_recharge_db()) as conn:
        assert SCHEMA_VERSION >= 6
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        assert "0007_followup_dependencies" in migrations
        cols = {row[1] for row in conn.execute("PRAGMA table_info(followups)").fetchall()}
        assert "conditions_json" in cols


def test_all_four_dependency_kinds_and_fail_closed_behavior(tmp_path: Path) -> None:
    # 1. FOLLOWUP_COMPLETED
    dep_cond_block = StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id="p1", on_failure="block")
    dep_cond_fail = StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id="p1", on_failure="fail")
    assert evaluate_condition(
        dep_cond_block, followup_lookup=lambda _i: SimpleNamespace(status="queued")
    ).satisfied is False
    assert evaluate_condition(
        dep_cond_block, followup_lookup=lambda _i: SimpleNamespace(status="sent")
    ).satisfied is True
    failed_block = evaluate_condition(
        dep_cond_block, followup_lookup=lambda _i: SimpleNamespace(status="failed")
    )
    assert failed_block.satisfied is False and failed_block.terminal_failure is False
    failed_term = evaluate_condition(
        dep_cond_fail, followup_lookup=lambda _i: SimpleNamespace(status="failed")
    )
    assert failed_term.satisfied is False and failed_term.terminal_failure is True
    missing_term = evaluate_condition(dep_cond_fail, followup_lookup=lambda _i: None)
    assert missing_term.satisfied is False and missing_term.terminal_failure is True

    # 2. NATIVE_TASK_COMPLETED
    native_cond = StepCondition(DependencyKind.NATIVE_TASK_COMPLETED, on_failure="fail")
    assert evaluate_condition(native_cond, target=_codex_target(task_status="Running")).satisfied is False
    assert evaluate_condition(native_cond, target=_codex_target(task_status="Waiting for approval")).satisfied is False
    assert evaluate_condition(native_cond, target=_codex_target(task_status="Idle")).satisfied is True
    assert evaluate_condition(native_cond, target=_codex_target(task_status="Complete")).satisfied is True
    assert evaluate_condition(native_cond, target=_codex_target(task_status="Saved")).satisfied is True
    err_res = evaluate_condition(native_cond, target=_codex_target(task_status="Error"))
    assert err_res.satisfied is False and err_res.terminal_failure is True

    # 3. EXIT_STATUS (real subprocess, argv only — never shell string)
    with pytest.raises(ValueError, match="argv"):
        StepCondition(DependencyKind.EXIT_STATUS, command="echo hi")  # type: ignore[arg-type]

    ok_cmd = StepCondition(DependencyKind.EXIT_STATUS, command=(sys.executable, "-c", "raise SystemExit(0)"))
    assert evaluate_condition(ok_cmd).satisfied is True

    bad_cmd = StepCondition(
        DependencyKind.EXIT_STATUS,
        command=(sys.executable, "-c", "raise SystemExit(2)"),
        on_failure="fail",
    )
    bad_res = evaluate_condition(bad_cmd)
    assert bad_res.satisfied is False and bad_res.terminal_failure is True

    timeout_cmd = StepCondition(
        DependencyKind.EXIT_STATUS,
        command=(sys.executable, "-c", "import time; time.sleep(2)"),
        timeout_seconds=0.1,
        on_failure="fail",
    )
    timeout_res = evaluate_condition(timeout_cmd)
    assert timeout_res.satisfied is False and "timed out" in timeout_res.detail.lower()

    # 4. STRUCTURED_RESULT (nested dotted keys, missing file, malformed JSON, bool vs int)
    result_file = tmp_path / "result.json"
    struct_cond = StepCondition(
        DependencyKind.STRUCTURED_RESULT,
        result_path=str(result_file),
        result_field="build.status",
        expected_value="ok",
        on_failure="fail",
    )
    missing_file_res = evaluate_condition(struct_cond)
    assert missing_file_res.satisfied is False and missing_file_res.terminal_failure is False

    result_file.write_text("{not valid json", encoding="utf-8")
    malformed_res = evaluate_condition(struct_cond)
    assert malformed_res.satisfied is False and malformed_res.terminal_failure is True

    result_file.write_text(json.dumps({"build": {"status": "ok", "count": 1}}), encoding="utf-8")
    assert evaluate_condition(struct_cond).satisfied is True

    bool_cond = StepCondition(
        DependencyKind.STRUCTURED_RESULT,
        result_path=str(result_file),
        result_field="build.count",
        expected_value=True,
    )
    assert evaluate_condition(bool_cond).satisfied is False

    # AND semantics: terminal failure takes precedence over earlier waiting condition.
    combined = evaluate_conditions(
        (dep_cond_block, bad_cmd),
        followup_lookup=lambda _i: SimpleNamespace(status="queued"),
    )
    assert combined.satisfied is False and combined.terminal_failure is True


def test_cycle_detection_and_followup_validation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    assert detect_dependency_cycle(1, [1], {}) is True
    assert detect_dependency_cycle(1, [2], {2: [1]}) is True
    assert detect_dependency_cycle(1, [2], {2: [3], 3: [1]}) is True
    assert detect_dependency_cycle(1, [2], {2: [3], 3: [4]}) is False

    target = _codex_target("t-cyc")
    a = followup_queue.add_followup(target, kind="message", text="step A")
    b = followup_queue.add_followup(
        target,
        kind="message",
        text="step B",
        conditions=(StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=a.id),),
    )
    c = followup_queue.add_followup(
        target,
        kind="message",
        text="step C",
        conditions=(StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=b.id),),
    )

    with pytest.raises(ValueError, match="Circular"):
        followup_queue.update_followup(
            a.id,
            target,
            conditions=(StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=a.id),),
        )
    with pytest.raises(ValueError, match="Circular"):
        followup_queue.update_followup(
            a.id,
            target,
            conditions=(StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=b.id),),
        )
    with pytest.raises(ValueError, match="Circular"):
        followup_queue.update_followup(
            a.id,
            target,
            conditions=(StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=c.id),),
        )


def test_predecessor_completion_failure_and_native_queue_gating(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(
        "recharge_ai_task.scheduler.execution_gate.evaluate_execution_gate",
        lambda _ctx: SimpleNamespace(allowed=True, reasons=(), detail=""),
    )
    target_a = _codex_target("t-a")
    target_b = _codex_target("t-b")

    step1 = followup_queue.add_followup(target_a, kind="message", text="step 1")
    step2_block = followup_queue.add_followup(
        target_b,
        kind="message",
        text="step 2 block",
        delivery_mode="native",
        conditions=(StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=step1.id, on_failure="block"),),
    )
    step2_fail = followup_queue.add_followup(
        target_b,
        kind="message",
        text="step 2 fail",
        conditions=(StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=step1.id, on_failure="fail"),),
    )

    # Conditional item must NOT be pushed to Codex native queue before predecessor completes.
    native_calls: list[str] = []

    class _FakeGoals:
        def __init__(self, *_a, **_kw):
            self.server = self

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def call(self, method: str, params: dict):
            native_calls.append(method)
            return {"queuedSubmission": {"id": "sub-1"}}

    monkeypatch.setattr("recharge_ai_task.goal_control.NativeGoals", _FakeGoals)
    blocked_native = followup_queue.push_codex_native_queue(
        target_b, step2_block, require_active=False
    )
    assert blocked_native.status == "skipped"
    assert native_calls == []
    assert followup_queue.get_followup(step2_block.id).status == "queued"

    # Predecessor failure with on_failure="fail" fails dependent item cleanly; on_failure="block" holds it.
    followup_queue._finish_item(step1.id, status="failed", detail="boom")
    res_block = followup_queue._dispatch_codex_watched(target_b, step2_block)
    assert res_block.status == "skipped"
    assert followup_queue.get_followup(step2_block.id).status == "queued"

    res_fail = followup_queue._dispatch_codex_watched(target_b, step2_fail)
    assert res_fail.status == "failed"
    assert followup_queue.get_followup(step2_fail.id).status == "failed"

    # Requeueing and completing predecessor unlocks the native queue push.
    followup_queue._finish_item(step1.id, status="sent", detail="done")
    unlocked = followup_queue.push_codex_native_queue(
        target_b, step2_block, require_active=False
    )
    assert unlocked.status == "native_queued"
    assert native_calls == ["thread/queue/add"]


def test_collect_scheduled_tasks_reports_unmet_dependency_conditions(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "cfg"))
    target = _codex_target("t-sched")
    AppConfig(desktop_targets=[target.to_dict()], recipient_keys=[target.key]).save()

    pred = followup_queue.add_followup(target, kind="message", text="first")
    dep = followup_queue.add_followup(
        target,
        kind="message",
        text="second",
        conditions=(
            StepCondition(DependencyKind.FOLLOWUP_COMPLETED, depends_on_id=pred.id),
            StepCondition(DependencyKind.EXIT_STATUS, command=(sys.executable, "-c", "pass")),
        ),
    )
    tasks = collect_scheduled_tasks(AppConfig.load(), now=100.0)
    dep_task = next(t for t in tasks if t.task_id == f"followup:{dep.id}")
    assert dep_task.state is TaskLifecycleState.WAITING_FOR_CONDITIONS
    assert f"Waiting on follow-up #{pred.id}" in dep_task.conditions
    assert "Condition: exit_status" in dep_task.conditions
