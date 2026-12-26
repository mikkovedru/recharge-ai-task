"""Tests for unified task lifecycle model and scheduler projection (Review item 3.4)."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest

from recharge_ai_task import followup_queue, queued_chats
from recharge_ai_task.config import AppConfig
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.new_chat import NewChatRequest
from recharge_ai_task.scheduler import (
    ScheduledTask,
    TaskLifecycleState,
    TaskOperationKind,
    collect_scheduled_tasks,
    followup_status_to_lifecycle,
    outcome_to_lifecycle_state,
    queued_chat_phase_to_lifecycle,
    validate_transition,
)
from recharge_ai_task.storage import RetryStore
from recharge_ai_task.targets import Target


def test_valid_lifecycle_transition_paths() -> None:
    # Full happy path
    state = TaskLifecycleState.QUEUED
    for nxt in (
        TaskLifecycleState.WAITING_FOR_CONDITIONS,
        TaskLifecycleState.READY,
        TaskLifecycleState.CLAIMED,
        TaskLifecycleState.DISPATCHED,
        TaskLifecycleState.ACCEPTED,
    ):
        state = validate_transition(state, nxt)
    assert state is TaskLifecycleState.ACCEPTED

    # Dispatched can resolve to rejected or uncertain; rejected can be explicitly requeued.
    assert validate_transition(TaskLifecycleState.DISPATCHED, TaskLifecycleState.UNCERTAIN) is TaskLifecycleState.UNCERTAIN
    rejected = validate_transition(TaskLifecycleState.DISPATCHED, TaskLifecycleState.REJECTED)
    assert validate_transition(rejected, TaskLifecycleState.QUEUED) is TaskLifecycleState.QUEUED


@pytest.mark.parametrize(
    "current,nxt",
    [
        (TaskLifecycleState.UNCERTAIN, TaskLifecycleState.CLAIMED),
        (TaskLifecycleState.UNCERTAIN, TaskLifecycleState.READY),
        (TaskLifecycleState.ACCEPTED, TaskLifecycleState.READY),
        (TaskLifecycleState.ACCEPTED, TaskLifecycleState.DISPATCHED),
        (TaskLifecycleState.QUEUED, TaskLifecycleState.ACCEPTED),
        (TaskLifecycleState.QUEUED, TaskLifecycleState.DISPATCHED),
    ],
)
def test_illegal_lifecycle_transitions_raise(current: TaskLifecycleState, nxt: TaskLifecycleState) -> None:
    with pytest.raises(ValueError, match="Illegal task lifecycle transition"):
        validate_transition(current, nxt)


@pytest.mark.parametrize(
    "outcome,expected",
    [
        (DeliveryOutcome.ACCEPTED, TaskLifecycleState.ACCEPTED),
        (DeliveryOutcome.ALREADY_SATISFIED, TaskLifecycleState.ACCEPTED),
        (DeliveryOutcome.PERMANENTLY_REJECTED, TaskLifecycleState.REJECTED),
        (DeliveryOutcome.UNCERTAIN, TaskLifecycleState.UNCERTAIN),
        (DeliveryOutcome.TEMPORARILY_WITHHELD, TaskLifecycleState.WAITING_FOR_CONDITIONS),
        (DeliveryOutcome.CANCELLED, TaskLifecycleState.WAITING_FOR_CONDITIONS),
    ],
)
def test_outcome_to_lifecycle_state(outcome: DeliveryOutcome, expected: TaskLifecycleState) -> None:
    assert outcome_to_lifecycle_state(outcome) is expected


def test_store_status_adapters_and_unknown_rejection() -> None:
    assert followup_status_to_lifecycle("queued") is TaskLifecycleState.QUEUED
    assert followup_status_to_lifecycle("dispatching") is TaskLifecycleState.CLAIMED
    assert followup_status_to_lifecycle("native_queued") is TaskLifecycleState.DISPATCHED
    assert followup_status_to_lifecycle("sent") is TaskLifecycleState.ACCEPTED
    assert followup_status_to_lifecycle("failed") is TaskLifecycleState.REJECTED
    assert followup_status_to_lifecycle("uncertain") is TaskLifecycleState.UNCERTAIN
    with pytest.raises(ValueError, match="Unknown follow-up status"):
        followup_status_to_lifecycle("mystery")

    assert queued_chat_phase_to_lifecycle("queued") is TaskLifecycleState.QUEUED
    assert queued_chat_phase_to_lifecycle("creating") is TaskLifecycleState.CLAIMED
    assert queued_chat_phase_to_lifecycle("created") is TaskLifecycleState.WAITING_FOR_CONDITIONS
    assert queued_chat_phase_to_lifecycle("started") is TaskLifecycleState.ACCEPTED
    assert queued_chat_phase_to_lifecycle("launched") is TaskLifecycleState.DISPATCHED
    assert queued_chat_phase_to_lifecycle("uncertain") is TaskLifecycleState.UNCERTAIN
    assert queued_chats.lifecycle_state("created") is TaskLifecycleState.WAITING_FOR_CONDITIONS
    with pytest.raises(ValueError, match="Unknown queued chat phase"):
        queued_chat_phase_to_lifecycle("mystery")


def test_collect_scheduled_tasks_unifies_recovery_followups_new_chats_and_ordering(
    tmp_path: Path, monkeypatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg_dir))
    work = tmp_path / "work"
    work.mkdir()
    profile = tmp_path / "codex"
    profile.mkdir()

    now = 1000.0
    codex_target = Target(
        "thread",
        "c-1",
        "Codex Recovery",
        provider="codex",
        instance=str(profile),
        send_prompt=True,
        send_goal=True,
    )
    gemini_target = Target(
        "session",
        "g-1",
        "Gemini Backoff",
        provider="gemini",
        instance=str(tmp_path),
        send_prompt=True,
        send_goal=False,
    )
    claude_target = Target(
        "session",
        "cl-1",
        "Claude Uncertain",
        provider="claude",
        instance=str(tmp_path),
        send_prompt=True,
        send_goal=False,
    )
    new_chat_target = queued_chats.queue_chat(
        NewChatRequest("codex", str(work), "Fresh chat", profile=str(profile))
    ).target
    with queued_chats._db() as db, db:
        db.execute("UPDATE tasks SET queued_at=? WHERE key=?", (now - 10.0, new_chat_target.key))

    followup_item = followup_queue.add_followup(codex_target, kind="message", text="After turn")
    RetryStore().record_attempt(
        gemini_target.key,
        provider="gemini",
        failure_id="fid-g1",
        outcome=DeliveryOutcome.TEMPORARILY_WITHHELD,
        detail="connection timeout",
        now=now,
    )
    RetryStore().record_attempt(
        claude_target.key,
        provider="claude",
        failure_id="fid-cl1",
        outcome=DeliveryOutcome.UNCERTAIN,
        detail="lost ack",
        now=now,
    )

    cfg = AppConfig(
        mode="desktop",
        goal_mode=True,
        grace_seconds=60,
        desktop_targets=[
            codex_target.to_dict(),
            gemini_target.to_dict(),
            claude_target.to_dict(),
            new_chat_target.to_dict(),
        ],
        recipient_keys=[codex_target.key, gemini_target.key, claude_target.key, new_chat_target.key],
    )
    cfg.save()

    tasks = collect_scheduled_tasks(cfg, quota_resets={"codex": now + 120.0}, now=now)
    by_id = {task.task_id: task for task in tasks}

    assert all(isinstance(t, ScheduledTask) for t in tasks)
    assert by_id[f"recovery:{codex_target.key}:prompt"].operation is TaskOperationKind.SEND_MESSAGE
    assert by_id[f"recovery:{codex_target.key}:goal"].operation is TaskOperationKind.RESUME_GOAL
    assert by_id[f"recovery:{codex_target.key}:prompt"].scheduled_at == now + 180.0
    assert "Waiting for quota reset" in by_id[f"recovery:{codex_target.key}:prompt"].conditions

    assert by_id[f"new_chat:{new_chat_target.key}"].operation is TaskOperationKind.CREATE_CHAT
    assert by_id[f"new_chat:{new_chat_target.key}"].state is TaskLifecycleState.WAITING_FOR_CONDITIONS
    assert by_id[f"new_chat:{new_chat_target.key}"].idempotency_key

    assert by_id[f"recovery:{gemini_target.key}:prompt"].state is TaskLifecycleState.WAITING_FOR_CONDITIONS
    assert by_id[f"recovery:{gemini_target.key}:prompt"].scheduled_at == now + 5.0
    assert "Waiting for backoff" in by_id[f"recovery:{gemini_target.key}:prompt"].conditions

    assert by_id[f"recovery:{claude_target.key}:prompt"].state is TaskLifecycleState.UNCERTAIN
    assert by_id[f"recovery:{claude_target.key}:prompt"].scheduled_at is None

    fu_task = by_id[f"followup:{followup_item.id}"]
    assert fu_task.source == "followup"
    assert fu_task.state is TaskLifecycleState.QUEUED
    assert fu_task.operation in (TaskOperationKind.PUSH_NATIVE_QUEUE, TaskOperationKind.SEND_MESSAGE)

    # Deterministic order: scheduled tasks ascending, then unscheduled tasks at the end.
    scheduled_times = [t.scheduled_at for t in tasks if t.scheduled_at is not None]
    assert scheduled_times == sorted(scheduled_times)
    seen_none = False
    for t in tasks:
        if t.scheduled_at is None:
            seen_none = True
        else:
            assert not seen_none


def test_timeline_collects_enabled_pings_without_provider_requests(monkeypatch):
    from datetime import datetime
    from recharge_ai_task.pings import PingConfig, PingStore
    from recharge_ai_task import ping_delivery
    now=1_700_000_040.0
    store=PingStore()
    slot=datetime.fromtimestamp(now+3600).strftime('%Y-%m-%d %H:%M')
    store.save(PingConfig(id='fixed-ping',provider='codex',label='Fixed ping',mode='specific_time',schedule_kind='once',once_at=slot))
    store.save(PingConfig(id='pool-ping',provider='antigravity',label='Pool ping',quota_group='Claude/GPT',next_run_at=now+600))
    store.save(PingConfig(id='unknown-ping',provider='claude'))
    store.save(PingConfig(id='running-ping',provider='muse',last_status='running'))
    store.save(PingConfig(id='paused-ping',provider='codex',enabled=False))
    monkeypatch.setattr(ping_delivery,'send_ping',lambda *args,**kwargs:pytest.fail('Timeline sent a ping'))
    monkeypatch.setattr(ping_delivery,'fetch_provider_quota',lambda *args,**kwargs:pytest.fail('Timeline fetched provider quota'))
    tasks={task.task_id:task for task in collect_scheduled_tasks(AppConfig(),now=now)}
    assert 'ping:paused-ping' not in tasks
    assert tasks['ping:fixed-ping'].operation is TaskOperationKind.QUOTA_PING
    assert tasks['ping:fixed-ping'].scheduled_at==now+3600
    assert tasks['ping:pool-ping'].scheduled_at==now+600 and tasks['ping:pool-ping'].timing_kind=='forecast'
    assert 'Quota pool: Claude/GPT' in tasks['ping:pool-ping'].conditions
    assert tasks['ping:unknown-ping'].scheduled_at is None
    assert tasks['ping:running-ping'].state is TaskLifecycleState.CLAIMED
    assert all(ping.ping_count==0 for ping in store.list_pings())


def test_timeline_projects_explicit_fifo_and_blocking_followup_dependencies(tmp_path, monkeypatch):
    from dataclasses import replace
    from recharge_ai_task.scheduler.dependencies import DependencyKind, StepCondition
    monkeypatch.setenv('RECHARGE_AI_TASK_CONFIG_DIR',str(tmp_path/'cfg'))
    target=Target('thread','chain','Queue',provider='codex',instance=str(tmp_path))
    first=followup_queue.add_followup(target,kind='message',text='First')
    second=followup_queue.add_followup(target,kind='message',text='Second',
        conditions=[StepCondition(kind=DependencyKind.FOLLOWUP_COMPLETED,depends_on_id=first.id)])
    def project(items):
        monkeypatch.setattr(followup_queue,'list_followups',lambda:items)
        return {t.task_id:t for t in collect_scheduled_tasks(AppConfig(),now=1000)}
    tasks=project([replace(first,status='failed'),second])
    assert tasks[f'followup:{first.id}'].state is TaskLifecycleState.REJECTED
    child=tasks[f'followup:{second.id}']
    assert child.depends_on==(f'followup:{first.id}',)
    assert child.queue_after==f'followup:{first.id}'
    tasks=project([replace(first,status='sent'),second])
    assert f'followup:{first.id}' not in tasks
    assert tasks[f'followup:{second.id}'].depends_on==()
    assert tasks[f'followup:{second.id}'].queue_after==''
    tasks=project([replace(first,status='native_queued'),replace(second,conditions=())])
    assert tasks[f'followup:{second.id}'].queue_after==''
    tasks=project([second])
    assert tasks[f'followup:{second.id}'].depends_on==(f'followup:{first.id}',)
