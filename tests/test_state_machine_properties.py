"""Property-based and stateful Hypothesis tests for scheduling and safety invariants."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from recharge_ai_task import followup_store, watch_state
from recharge_ai_task.delivery_policy import LimitReached, UsageLedger, effective_message
from recharge_ai_task.domain.errors import DeliveryUncertain, SessionBusy
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.provider_registry import PROVIDER_REGISTRY
from recharge_ai_task.scheduler.execution_gate import (
    BlockReason,
    ExecutionContext,
    evaluate_execution_gate,
)
from recharge_ai_task.storage.idempotency import (
    IdempotencyAlreadySatisfied,
    IdempotencyStore,
    make_operation_key,
)
from recharge_ai_task.targets import Target
from recharge_ai_task.watch import WatchState

ALL_PROVIDERS = tuple(PROVIDER_REGISTRY.keys())


class IdempotencyUncertainMachine(RuleBasedStateMachine):
    """Invariant: uncertain records block automatic reserve() until explicit resolution."""

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "recharge.sqlite"
        self.store = IdempotencyStore(self.db_path)
        self.cycle_seq = 0
        self.records: dict[str, tuple[str, str, str, str]] = {}  # key -> (session, action, cycle, state)

    def teardown(self) -> None:
        self._tmpdir.cleanup()

    def _uncertain_scopes(self) -> set[tuple[str, str]]:
        return {(sess, act) for sess, act, _cycle, state in self.records.values() if state == "uncertain"}

    @rule(
        session=st.sampled_from(["s1", "s2"]),
        action=st.sampled_from(["prompt", "goal"]),
    )
    def reserve_new_cycle(self, session: str, action: str) -> None:
        self.cycle_seq += 1
        cycle = f"cycle-{self.cycle_seq}"
        op_key = make_operation_key(
            provider="codex",
            profile="/p",
            session_key=session,
            recovery_cycle=cycle,
            action=action,
            operation_uuid=f"op-{self.cycle_seq}",
        )
        if (session, action) in self._uncertain_scopes():
            with pytest.raises(DeliveryUncertain):
                self.store.reserve(op_key)
            assert op_key.idempotency_key not in self.records
            return
        record = self.store.reserve(op_key)
        assert record.state == "reserved"
        self.records[record.idempotency_key] = (session, action, cycle, "reserved")

    @rule(data=st.data())
    def dispatch(self, data: st.DataObject) -> None:
        reserved = [k for k, v in self.records.items() if v[3] == "reserved"]
        if not reserved:
            return
        key = data.draw(st.sampled_from(reserved))
        rec = self.store.mark_dispatched(key)
        assert rec.state == "dispatched"
        sess, act, cycle, _ = self.records[key]
        self.records[key] = (sess, act, cycle, "dispatched")

    @rule(
        data=st.data(),
        outcome=st.sampled_from([
            DeliveryOutcome.ACCEPTED,
            DeliveryOutcome.PERMANENTLY_REJECTED,
            DeliveryOutcome.UNCERTAIN,
        ]),
    )
    def finish(self, data: st.DataObject, outcome: DeliveryOutcome) -> None:
        candidates = [k for k, v in self.records.items() if v[3] in {"reserved", "dispatched"}]
        if not candidates:
            return
        key = data.draw(st.sampled_from(candidates))
        rec = self.store.mark_outcome(key, outcome, detail="step")
        expected = "accepted" if outcome is DeliveryOutcome.ACCEPTED else "uncertain" if outcome is DeliveryOutcome.UNCERTAIN else "rejected"
        assert rec.state == expected
        sess, act, cycle, _ = self.records[key]
        self.records[key] = (sess, act, cycle, expected)

    @rule(
        data=st.data(),
        resolution=st.sampled_from(["accepted", "rejected", "cancelled"]),
    )
    def resolve_uncertain(self, data: st.DataObject, resolution: str) -> None:
        uncertain = [k for k, v in self.records.items() if v[3] == "uncertain"]
        if not uncertain:
            return
        key = data.draw(st.sampled_from(uncertain))
        rec = self.store.resolve_uncertain(key, resolution=resolution, detail="inspected")
        assert rec.state == resolution
        sess, act, cycle, _ = self.records[key]
        self.records[key] = (sess, act, cycle, resolution)

    @rule(data=st.data())
    def replay_same_cycle_fails(self, data: st.DataObject) -> None:
        existing = list(self.records.items())
        if not existing:
            return
        _idem_key, (sess, act, cycle, state) = data.draw(st.sampled_from(existing))
        op_key = make_operation_key(
            provider="codex",
            profile="/p",
            session_key=sess,
            recovery_cycle=cycle,
            action=act,
            operation_uuid="replay-probe",
        )
        if (sess, act) in self._uncertain_scopes():
            with pytest.raises(DeliveryUncertain):
                self.store.reserve(op_key)
        elif state == "accepted":
            with pytest.raises(IdempotencyAlreadySatisfied):
                self.store.reserve(op_key)
        elif state in {"reserved", "dispatched"}:
            with pytest.raises(SessionBusy):
                self.store.reserve(op_key)

    @invariant()
    def uncertain_scopes_always_blocked(self) -> None:
        for session in ("s1", "s2"):
            for action in ("prompt", "goal"):
                expected = (session, action) in self._uncertain_scopes()
                assert self.store.has_unresolved_uncertain(session, action=action) is expected
                if expected:
                    probe = make_operation_key(
                        provider="codex",
                        profile="/p",
                        session_key=session,
                        recovery_cycle="probe-invariant",
                        action=action,
                        operation_uuid="probe",
                    )
                    with pytest.raises(DeliveryUncertain):
                        self.store.reserve(probe)


class OneUsePromptMachine(RuleBasedStateMachine):
    """Invariant: a one-use custom prompt token is never replayed after sent/uncertain."""

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_cfg = os.environ.get("RECHARGE_AI_TASK_CONFIG_DIR")
        os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._tmpdir.name
        self.ledger = UsageLedger()
        self.target = Target(
            kind="thread",
            id="one-use-thread",
            title="One use",
            provider="codex",
            custom_prompt="ONCE_CUSTOM",
            custom_prompt_once="tok-1",
        )
        self.default_text = "DEFAULT_FALLBACK"
        self.pending: list[tuple[int, bool]] = []  # (attempt_id, is_custom)
        self.permanently_consumed = False
        self.custom_in_flight = 0
        self.custom_sent_or_uncertain = 0

    def teardown(self) -> None:
        if self._prev_cfg is None:
            os.environ.pop("RECHARGE_AI_TASK_CONFIG_DIR", None)
        else:
            os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._prev_cfg
        self._tmpdir.cleanup()

    @rule()
    def reserve_prompt(self) -> None:
        attempt, text = self.ledger.reserve_prompt(
            self.target,
            None,
            self.target.custom_prompt,
            self.default_text,
        )
        is_custom = text == "ONCE_CUSTOM"
        if is_custom:
            assert not self.permanently_consumed
            assert self.custom_in_flight == 0
            self.custom_in_flight += 1
        else:
            assert text == self.default_text
        self.pending.append((attempt, is_custom))

    @rule(data=st.data(), state=st.sampled_from(["sent", "uncertain", "failed"]))
    def finish_pending(self, data: st.DataObject, state: str) -> None:
        if not self.pending:
            return
        idx = data.draw(st.integers(min_value=0, max_value=len(self.pending) - 1))
        attempt, is_custom = self.pending.pop(idx)
        self.ledger.finish(attempt, state, detail=state)
        if is_custom:
            self.custom_in_flight -= 1
            if state in {"sent", "uncertain"}:
                self.permanently_consumed = True
                self.custom_sent_or_uncertain += 1

    @rule()
    def reset_when_idle(self) -> None:
        if self.pending:
            with pytest.raises(ValueError, match="still in progress"):
                self.ledger.reset([self.target.key])
            return
        self.ledger.reset([self.target.key])

    @invariant()
    def once_token_never_replayed(self) -> None:
        assert self.custom_in_flight <= 1
        assert self.custom_sent_or_uncertain <= 1
        once_state = self.ledger.once_state(self.target.key, self.target.custom_prompt_once)
        if self.permanently_consumed:
            assert once_state in {"sent", "uncertain"}
            assert effective_message(self.target, self.default_text) == self.default_text


class CheckpointIsolationMachine(RuleBasedStateMachine):
    """Invariant: mutating one provider/profile checkpoint never alters another scope."""

    SCOPES = (
        ("codex", "/profiles/alpha"),
        ("codex", "/profiles/beta"),
        ("claude", "/profiles/claude"),
        ("antigravity", "/profiles/agy"),
    )

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_cfg = os.environ.get("RECHARGE_AI_TASK_CONFIG_DIR")
        os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._tmpdir.name
        self.expected: dict[tuple[str, str], tuple[frozenset[str], bool, bool]] = {
            scope: (frozenset(), False, False) for scope in self.SCOPES
        }

    def teardown(self) -> None:
        if self._prev_cfg is None:
            os.environ.pop("RECHARGE_AI_TASK_CONFIG_DIR", None)
        else:
            os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._prev_cfg
        self._tmpdir.cleanup()

    @rule(
        scope=st.sampled_from(SCOPES),
        delivered=st.frozensets(st.sampled_from(["a", "b", "c", "d"])),
        pending=st.booleans(),
        awaiting=st.booleans(),
    )
    def save_scope_state(
        self,
        scope: tuple[str, str],
        delivered: frozenset[str],
        pending: bool,
        awaiting: bool,
    ) -> None:
        provider, profile = scope
        state = WatchState(
            delivered=set(delivered),
            pending=pending,
            awaiting_initial_block=awaiting,
        )
        watch_state.save_scope(provider, state, profile=profile)
        self.expected[scope] = (delivered, pending, awaiting)

    @invariant()
    def scopes_remain_isolated(self) -> None:
        for (provider, profile), (exp_delivered, exp_pending, exp_awaiting) in self.expected.items():
            loaded = watch_state.load_scope(provider, profile=profile)
            assert frozenset(loaded.delivered) == exp_delivered
            assert loaded.pending is exp_pending
            assert loaded.awaiting_initial_block is exp_awaiting


class AllowanceCeilingMachine(RuleBasedStateMachine):
    """Invariant: confirmed + pending + uncertain attempts never exceed configured limit."""

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "recharge.sqlite"
        self.ledger = UsageLedger(self.db_path)
        self.target_key = "codex|p|thread|t1"
        self.limit = 1
        self.pending: list[int] = []
        self.sent = 0
        self.uncertain = 0

    def teardown(self) -> None:
        self._tmpdir.cleanup()

    @initialize(limit=st.integers(min_value=1, max_value=6))
    def pick_limit(self, limit: int) -> None:
        self.limit = limit

    @rule()
    def reserve(self) -> None:
        total_used = self.sent + self.uncertain + len(self.pending)
        if total_used >= self.limit:
            with pytest.raises(LimitReached):
                self.ledger.reserve(self.target_key, "prompt", self.limit)
            return
        attempt = self.ledger.reserve(self.target_key, "prompt", self.limit)
        self.pending.append(attempt)

    @rule(data=st.data(), state=st.sampled_from(["sent", "uncertain", "failed"]))
    def finish(self, data: st.DataObject, state: str) -> None:
        if not self.pending:
            return
        idx = data.draw(st.integers(min_value=0, max_value=len(self.pending) - 1))
        attempt = self.pending.pop(idx)
        self.ledger.finish(attempt, state, detail=state)
        if state == "sent":
            self.sent += 1
        elif state == "uncertain":
            self.uncertain += 1

    @rule()
    def reset(self) -> None:
        if self.pending:
            with pytest.raises(ValueError, match="still in progress"):
                self.ledger.reset([self.target_key])
            return
        self.ledger.reset([self.target_key])
        self.sent = 0
        self.uncertain = 0

    @invariant()
    def ceiling_holds_strictly(self) -> None:
        usage = self.ledger.usage(self.target_key, "prompt")
        expected_used = self.sent + self.uncertain + len(self.pending)
        expected_uncertain = self.uncertain + len(self.pending)
        assert usage.used == expected_used
        assert usage.uncertain == expected_uncertain
        assert usage.used <= self.limit


class FollowUpOrderingMachine(RuleBasedStateMachine):
    """Invariant: active queued follow-up positions remain strictly monotonic and unique."""

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_cfg = os.environ.get("RECHARGE_AI_TASK_CONFIG_DIR")
        os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._tmpdir.name
        self.target = Target("thread", "ord-1", "Order Test", provider="codex")
        self.seq = 0
        self.statuses: dict[str, str] = {}

    def teardown(self) -> None:
        if self._prev_cfg is None:
            os.environ.pop("RECHARGE_AI_TASK_CONFIG_DIR", None)
        else:
            os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._prev_cfg
        self._tmpdir.cleanup()

    @rule()
    def add_item(self) -> None:
        self.seq += 1
        item = followup_store.add_followup(self.target, text=f"step-{self.seq}")
        self.statuses[item.id] = "queued"

    @rule(data=st.data(), delta=st.sampled_from([-1, 1]))
    def move_item(self, data: st.DataObject, delta: int) -> None:
        queued = [item_id for item_id, status in self.statuses.items() if status == "queued"]
        if not queued:
            return
        item_id = data.draw(st.sampled_from(queued))
        followup_store.move_followup(item_id, delta)

    @rule(data=st.data())
    def delete_queued(self, data: st.DataObject) -> None:
        queued = [item_id for item_id, status in self.statuses.items() if status == "queued"]
        if not queued:
            return
        item_id = data.draw(st.sampled_from(queued))
        assert followup_store.delete_followup(item_id) is True
        self.statuses.pop(item_id, None)

    @rule(data=st.data())
    def fail_queued(self, data: st.DataObject) -> None:
        queued = [item_id for item_id, status in self.statuses.items() if status == "queued"]
        if not queued:
            return
        item_id = data.draw(st.sampled_from(queued))
        followup_store.finish_item(item_id, status="failed", detail="transient")
        self.statuses[item_id] = "failed"

    @rule(data=st.data())
    def requeue_failed(self, data: st.DataObject) -> None:
        failed = [item_id for item_id, status in self.statuses.items() if status == "failed"]
        if not failed:
            return
        item_id = data.draw(st.sampled_from(failed))
        followup_store.requeue_followup(item_id)
        self.statuses[item_id] = "queued"

    @invariant()
    def positions_strictly_monotonic_and_fifo(self) -> None:
        all_items = followup_store.list_followups(self.target.key)
        all_positions = [item.position for item in all_items]
        assert len(all_positions) == len(set(all_positions))
        queued = [item for item in all_items if item.status == "queued"]
        queued_positions = [item.position for item in queued]
        assert queued_positions == sorted(queued_positions)
        assert len(queued_positions) == len(set(queued_positions))
        pending = followup_store.list_followups(self.target.key, pending_only=True)
        assert [item.id for item in pending] == [item.id for item in queued]


class NativeQueueTrackingMachine(RuleBasedStateMachine):
    """Invariant: native_queued and uncertain items are never silently deleted."""

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_cfg = os.environ.get("RECHARGE_AI_TASK_CONFIG_DIR")
        os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._tmpdir.name
        self.target = Target("thread", "nat-1", "Native Tracking", provider="codex")
        self.seq = 0
        self.statuses: dict[str, str] = {}

    def teardown(self) -> None:
        if self._prev_cfg is None:
            os.environ.pop("RECHARGE_AI_TASK_CONFIG_DIR", None)
        else:
            os.environ["RECHARGE_AI_TASK_CONFIG_DIR"] = self._prev_cfg
        self._tmpdir.cleanup()

    @rule()
    def add_item(self) -> None:
        self.seq += 1
        item = followup_store.add_followup(self.target, text=f"native-{self.seq}")
        self.statuses[item.id] = "queued"

    @rule(data=st.data(), new_status=st.sampled_from(["native_queued", "uncertain", "sent"]))
    def transition_queued(self, data: st.DataObject, new_status: str) -> None:
        queued = [item_id for item_id, status in self.statuses.items() if status == "queued"]
        if not queued:
            return
        item_id = data.draw(st.sampled_from(queued))
        followup_store.finish_item(item_id, status=new_status, detail=new_status)
        self.statuses[item_id] = new_status

    @rule(data=st.data())
    def attempt_delete_without_stop_tracking(self, data: st.DataObject) -> None:
        if not self.statuses:
            return
        item_id = data.draw(st.sampled_from(list(self.statuses)))
        status = self.statuses[item_id]
        deleted = followup_store.delete_followup(item_id, allow_stop_tracking=False)
        if status in {"native_queued", "uncertain"}:
            assert deleted is False
            assert followup_store.get_followup(item_id) is not None
        else:
            assert deleted is True
            assert followup_store.get_followup(item_id) is None
            self.statuses.pop(item_id, None)

    @rule(data=st.data())
    def stop_tracking(self, data: st.DataObject) -> None:
        if not self.statuses:
            return
        item_id = data.draw(st.sampled_from(list(self.statuses)))
        status = self.statuses[item_id]
        stopped = followup_store.stop_tracking_followup(item_id)
        if status in {"native_queued", "uncertain"}:
            assert stopped is True
            assert followup_store.get_followup(item_id) is None
            self.statuses.pop(item_id, None)
        else:
            assert stopped is False
            assert followup_store.get_followup(item_id) is not None

    @invariant()
    def tracked_remote_or_uncertain_items_preserved(self) -> None:
        for item_id, status in self.statuses.items():
            row = followup_store.get_followup(item_id)
            assert row is not None
            assert row.status == status


@settings(max_examples=120, deadline=None)
@given(
    provider=st.sampled_from(ALL_PROVIDERS),
    global_paused=st.booleans(),
    paused_providers=st.frozensets(st.sampled_from(ALL_PROVIDERS)),
    settings_readable=st.booleans(),
    unresolved_uncertain=st.booleans(),
    target_cwd=st.sampled_from(["/work/alpha", "/work/beta", ""]),
    expected_cwd=st.sampled_from(["/work/alpha", "/work/beta", ""]),
    manual=st.booleans(),
    task_status=st.sampled_from(["Idle", "Running", "Waiting for approval", "Unavailable"]),
    goal_status=st.sampled_from(["No goal", "Active", "Paused", "Completed"]),
    action=st.sampled_from(["prompt", "goal"]),
    quota_known=st.sampled_from([None, True, False]),
)
def test_execution_gate_fail_closed_property(
    provider: str,
    global_paused: bool,
    paused_providers: frozenset[str],
    settings_readable: bool,
    unresolved_uncertain: bool,
    target_cwd: str,
    expected_cwd: str,
    manual: bool,
    task_status: str,
    goal_status: str,
    action: str,
    quota_known: bool | None,
) -> None:
    kind = "thread" if provider == "codex" else "session"
    target = Target(
        kind=kind,
        id="gate-id",
        title="Gate chat",
        cwd=target_cwd,
        provider=provider,
        task_status=task_status,
        goal_status=goal_status,
    )
    decision = evaluate_execution_gate(
        ExecutionContext(
            target=target,
            action=action,
            manual=manual,
            global_paused=global_paused,
            paused_providers=paused_providers,
            quota_known=quota_known,
            settings_readable=settings_readable,
            expected_cwd=expected_cwd,
            unresolved_uncertain=unresolved_uncertain,
        )
    )

    if not settings_readable:
        assert not decision.allowed
        assert BlockReason.UNREADABLE_SETTINGS in decision.reasons
    if unresolved_uncertain:
        assert not decision.allowed
        assert BlockReason.UNRESOLVED_UNCERTAIN in decision.reasons
    exp_norm = os.path.realpath(expected_cwd) if expected_cwd else ""
    act_norm = os.path.realpath(target_cwd) if target_cwd else ""
    if exp_norm and exp_norm != act_norm:
        assert not decision.allowed
        assert BlockReason.CHANGED_PROJECT_PATH in decision.reasons
    if not manual and global_paused:
        assert not decision.allowed
        assert BlockReason.GLOBAL_PAUSED in decision.reasons
    if not manual and provider in paused_providers:
        assert not decision.allowed
        assert BlockReason.PROVIDER_PAUSED in decision.reasons


def _apply_machine_settings(machine_cls: type[RuleBasedStateMachine], *, max_examples: int, steps: int):
    machine_cls.TestCase.settings = settings(
        max_examples=max_examples,
        stateful_step_count=steps,
        deadline=None,
    )
    return machine_cls.TestCase


TestIdempotencyUncertainMachine = _apply_machine_settings(IdempotencyUncertainMachine, max_examples=12, steps=12)
TestOneUsePromptMachine = _apply_machine_settings(OneUsePromptMachine, max_examples=12, steps=12)
TestCheckpointIsolationMachine = _apply_machine_settings(CheckpointIsolationMachine, max_examples=12, steps=12)
TestAllowanceCeilingMachine = _apply_machine_settings(AllowanceCeilingMachine, max_examples=12, steps=12)
TestFollowUpOrderingMachine = _apply_machine_settings(FollowUpOrderingMachine, max_examples=12, steps=12)
TestNativeQueueTrackingMachine = _apply_machine_settings(NativeQueueTrackingMachine, max_examples=12, steps=12)
