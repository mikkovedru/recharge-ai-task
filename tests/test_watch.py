"""Desktop quota-reset delivery state transitions, without real waits."""
from dataclasses import replace
import pytest

from recharge_ai_task.quota import Quota, RateWindow
from recharge_ai_task import watch
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.targets import Target
from recharge_ai_task.target_delivery import DeliveryResult

A = Target("thread", "a", "A")
B = Target("thread", "b", "B")
BLOCKED = Quota("test", RateWindow(100, 300, 100), None, True)
AVAILABLE = replace(BLOCKED, primary=RateWindow(0, 300, 200), rate_limit_reached=False)


def run_snapshots(monkeypatch, snapshots, *, selected=(A,), grace=0, outcomes=(), goal=False, recovery_calls=None, state=None, poll=30):
    sequence = iter(snapshots)
    quota = [snapshots[-1]]
    now = [100.0]
    sent = []
    replies = iter(outcomes)
    waits = []
    class Stop:
        def is_set(self): return len(waits) >= len(snapshots)
        def wait(self, seconds):
            waits.append(seconds)
            now[0] += seconds
    def fetch(_):
        value = next(sequence, quota[0])
        if isinstance(value, Exception):
            raise value
        quota[0] = value
        return value
    def deliver(targets, text, **_):
        sent.append((targets[0].id, text, now[0]))
        success, retryable = next(replies, (True, True))
        return [DeliveryResult(targets[0], success, "result", retryable)]
    monkeypatch.setattr(watch, "discover_codex", lambda _: "codex")
    monkeypatch.setattr(watch, "fetch_quota", fetch)
    monkeypatch.setattr(watch, "deliver_targets", deliver)
    def recover(target, text, **kwargs):
        if recovery_calls is not None: recovery_calls.append(target.id)
        return deliver([target], text, **kwargs)[0]
    monkeypatch.setattr(watch, "recover_target", recover)
    monkeypatch.setattr(watch, "quota_stopped_targets", lambda _, **kwargs: (set(), []))
    monkeypatch.setattr(watch.time, "time", lambda: now[0])
    config = watch.WatchConfig(desktop_targets=selected, grace_seconds=grace, goal_mode=goal, state=state, poll_seconds=poll)
    assert watch.run_desktop_watch(config, Stop()) == 0
    return sent, waits


@pytest.mark.parametrize("snapshot,pending,wake_at,outcomes,phase", [
    (BLOCKED, False, 0, (), "waiting_quota"),
    (AVAILABLE, False, 0, (), "monitoring"),
    (RuntimeError("offline"), False, 0, (), "quota_unavailable"),
    (AVAILABLE, True, 110, (), "grace_period"),
    (AVAILABLE, True, 0, [(False, True)], "retry_pending"),
])
def test_overview_reports_actual_worker_wait(monkeypatch, snapshot, pending, wake_at, outcomes, phase):
    state = watch.WatchState(startup_checked=True, pending=pending, wake_at=wake_at)
    _, waits = run_snapshots(monkeypatch, [snapshot], outcomes=outcomes, state=state)
    assert {key: state.progress[key] for key in ("phase", "next_check_at", "checked_at")} == {"phase": phase, "next_check_at": 100 + waits[0],
                              "checked_at": None if isinstance(snapshot, Exception) else 100}


def test_desktop_watch_sends_after_confirmed_reset(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [BLOCKED, AVAILABLE, AVAILABLE], goal=True)
    assert [(target, text) for target, text, _ in sent] == [("a", "Continue, and ping subagents if needed.")]


def test_no_signal_while_api_still_reports_exhaustion(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [BLOCKED] * 3)
    assert sent == []


def test_automatic_start_does_not_replay_saved_recovery_before_exhaustion(monkeypatch):
    state = watch.WatchState(pending=True, waiting_for_quota=True,
                             awaiting_initial_block=True)
    sent, _ = run_snapshots(monkeypatch, [AVAILABLE, AVAILABLE], state=state, goal=True)
    assert not sent and state.awaiting_initial_block
    assert state.progress['phase'] == 'monitoring'
    assert not state.progress['pending_cycle'] and state.progress['pending_recipients'] == 0


def test_automatic_start_arms_after_current_block_then_recovers(monkeypatch):
    state = watch.WatchState(pending=True, delivered={A.key}, seen_resets={(300, 100)},
                             awaiting_initial_block=True)
    sent, _ = run_snapshots(monkeypatch, [AVAILABLE, BLOCKED, AVAILABLE], state=state)
    assert len(sent) == 1 and sent[0][2] == 160
    assert not state.awaiting_initial_block


def test_weekly_limit_must_also_reset(monkeypatch):
    both = replace(BLOCKED, secondary=RateWindow(100, 10080, 160))
    weekly = replace(AVAILABLE, secondary=both.secondary, rate_limit_reached=True)
    sent, waits = run_snapshots(monkeypatch, [both, weekly, AVAILABLE, AVAILABLE], grace=10)
    assert waits[0] == waits[1] == 30
    assert len(sent) == 1 and sent[0][2] == 170


def test_failed_target_retries_after_quota_becomes_available(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [BLOCKED, AVAILABLE, AVAILABLE, AVAILABLE],
        selected=(A, B), outcomes=[(True, True), (False, True), (True, True)], goal=True)
    assert [(target, text) for target, text, _ in sent] == [
        ("a", "Continue, and ping subagents if needed."), ("b", "Continue, and ping subagents if needed."), ("b", "Continue, and ping subagents if needed.")]


def test_uncertain_target_is_not_repeated_after_reset(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [BLOCKED, AVAILABLE, AVAILABLE], outcomes=[(False, False)])
    assert len(sent) == 1


def test_quota_error_at_reset_does_not_send(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [BLOCKED, RuntimeError("offline"), AVAILABLE])
    assert len(sent) == 1 and sent[0][2] == 160


def test_new_reset_sends_once_again(monkeypatch):
    blocked_again = replace(BLOCKED, primary=RateWindow(100, 300, 200))
    available_again = replace(AVAILABLE, primary=RateWindow(0, 300, 300))
    sent, _ = run_snapshots(monkeypatch, [BLOCKED, AVAILABLE, AVAILABLE, blocked_again, available_again], goal=True)
    assert [(target, text) for target, text, _ in sent] == [("a", "Continue, and ping subagents if needed."), ("a", "Continue, and ping subagents if needed.")]


def test_grace_period_is_retained_after_api_recovers(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [BLOCKED] + [AVAILABLE] * 8, grace=90)
    assert len(sent) == 1 and sent[0][2] == 220


def test_available_quota_without_observed_block_does_not_send(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [AVAILABLE, AVAILABLE])
    assert sent == []


def test_limit_flag_without_full_window_blocks_delivery(monkeypatch):
    sent, _ = run_snapshots(monkeypatch, [BLOCKED, replace(AVAILABLE, rate_limit_reached=True), AVAILABLE])
    assert len(sent) == 1 and sent[0][2] == 160


def test_partial_stale_snapshot_does_not_rearm_completed_reset(monkeypatch):
    both = replace(BLOCKED, secondary=RateWindow(100, 10080, 160))
    weekly_stale = replace(AVAILABLE, secondary=both.secondary, rate_limit_reached=True)
    sent, _ = run_snapshots(monkeypatch, [both, AVAILABLE, weekly_stale, AVAILABLE, AVAILABLE])
    assert len(sent) == 1


def test_startup_recovers_only_quota_stopped_goals(monkeypatch):
    sent = []
    monkeypatch.setattr(watch, "discover_codex", lambda _: "codex")
    monkeypatch.setattr(watch, "fetch_quota", lambda _: AVAILABLE)
    monkeypatch.setattr(watch, "quota_stopped_targets", lambda _, **kwargs: ({B.key}, []))
    monkeypatch.setattr(watch, "recover_target", lambda target, text, **_: sent.append(target.id) or DeliveryResult(target, True, "Verified"))
    now, waits = [100.0], []
    class Stop:
        def is_set(self): return len(waits) >= 3
        def wait(self, seconds): waits.append(seconds); now[0] += seconds
    monkeypatch.setattr(watch.time, "time", lambda: now[0])
    watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(A, B), goal_mode=True, grace_seconds=10), Stop())
    assert sent == ["b"] and waits[0] == 10


def test_each_reset_uses_native_recovery(monkeypatch):
    calls = []
    blocked_again = replace(BLOCKED, primary=RateWindow(100, 300, 200))
    available_again = replace(AVAILABLE, primary=RateWindow(0, 300, 300))
    sent, _ = run_snapshots(monkeypatch, [BLOCKED, AVAILABLE, AVAILABLE, blocked_again, available_again], goal=True, recovery_calls=calls)
    assert [text for _, text, _ in sent] == ["Continue, and ping subagents if needed.", "Continue, and ping subagents if needed."]
    assert calls == ["a", "a"]


def test_watch_retries_goal_only_after_accepted_message_and_restart(monkeypatch):
    from recharge_ai_task import goal_control, watch_state
    from recharge_ai_task.domain.outcomes import ActionOutcome, DeliveryOutcome

    target=Target('thread','chosen','Chat',instance='/profile',provider='codex',send_prompt=True,send_goal=True)
    state=watch.WatchState(startup_checked=True,pending=True,seen_resets={(300,100)})
    clock=[100.0]
    sends=[]
    goal={'threadId':'chosen','goalId':'g','objective':'Keep working','createdAt':10,
          'createdAtMs':10000,'tokenBudget':200,'status':'usageLimited'}
    class Goals:
        def __init__(self,*args): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get(self,thread): assert thread=='chosen'; return dict(goal)
    monkeypatch.setattr(goal_control,'NativeGoals',Goals)
    def send(targets,text,**kwargs):
        current=targets[0]
        sends.append((current.send_prompt,current.send_goal,kwargs.get('expected_goals')))
        if current.send_prompt:
            return [DeliveryResult(current,False,'Goal failed before activation; Message accepted',
                action_outcomes=(
                    ActionOutcome('goal',DeliveryOutcome.TEMPORARILY_WITHHELD,'pre-activation failure'),
                    ActionOutcome('prompt',DeliveryOutcome.ACCEPTED,'message accepted')))]
        goal['status']='active'
        return [DeliveryResult(current,True,'Goal active',completed_actions=('goal',),
            action_outcomes=(ActionOutcome('goal',DeliveryOutcome.ACCEPTED,'Goal active'),))]
    monkeypatch.setattr(watch,'send_signals',send)
    monkeypatch.setattr(watch,'discover_codex',lambda _:'codex')
    monkeypatch.setattr(watch,'fetch_quota',lambda *args,**kwargs:AVAILABLE)
    monkeypatch.setattr(watch.time,'time',lambda:clock[0])
    class OneWait:
        def __init__(self): self.waits=0
        def is_set(self): return self.waits>=1
        def wait(self,seconds): self.waits+=1; clock[0]+=seconds

    assert watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(target,),state=state,poll_seconds=60,profile='/profile'),OneWait())==0
    assert sends==[(True,True,{target.key:{key:goal[key] for key in goal_control.GOAL_IDENTITY_FIELDS}})]
    assert state.completed_actions[target.key]==['prompt']
    assert state.goal_continuations[target.key]['next_at']==105.0
    state=watch_state.from_dict(watch_state.to_dict(state))
    clock[0]=105.0
    assert watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(target,),state=state,poll_seconds=60,profile='/profile'),OneWait())==0
    assert sends[1][0:2]==(False,True)
    assert sends[1][2]=={target.key:{key:goal[key] for key in goal_control.GOAL_IDENTITY_FIELDS}}
    assert state.completed_actions[target.key]==['goal','prompt']
    assert state.goal_continuations[target.key]['state']=='satisfied'


@pytest.mark.parametrize('outcome,skipped,expected_state,next_wait', [
    (DeliveryOutcome.ALREADY_SATISFIED,True,'pending',10),
    (DeliveryOutcome.UNCERTAIN,False,'uncertain',60),
])
def test_watch_goal_continuation_does_not_mark_skips_or_uncertainty_complete(
        monkeypatch,outcome,skipped,expected_state,next_wait):
    from recharge_ai_task import goal_control
    from recharge_ai_task.domain.outcomes import ActionOutcome, DeliveryOutcome

    target=Target('thread','chosen','Chat',instance='/profile',provider='codex',send_prompt=True,send_goal=True)
    fingerprint={'threadId':'chosen','goalId':'g','objective':'Keep working','createdAt':10,
                 'createdAtMs':10000,'tokenBudget':200}
    record=watch._goal_continuation_record('/profile',fingerprint,95.0)
    record['next_at']=100.0
    state=watch.WatchState(startup_checked=True,pending=True,completed_actions={target.key:['prompt']},
        goal_continuations={target.key:record},seen_resets={(300,100)})
    goal={'threadId':'chosen','goalId':'g','objective':'Keep working','createdAt':10,
          'createdAtMs':10000,'tokenBudget':200,'status':'usageLimited'}
    class Goals:
        def __init__(self,*args): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get(self,thread): return dict(goal)
    monkeypatch.setattr(goal_control,'NativeGoals',Goals)
    calls=[]
    def send(targets,text,**kwargs):
        calls.append((targets[0].send_prompt,targets[0].send_goal))
        return [DeliveryResult(targets[0],False,'Goal result',skipped=skipped,
            uncertain=outcome==DeliveryOutcome.UNCERTAIN,
            action_outcomes=(ActionOutcome('goal',outcome,'Goal result'),))]
    monkeypatch.setattr(watch,'send_signals',send)
    monkeypatch.setattr(watch,'discover_codex',lambda _:'codex')
    monkeypatch.setattr(watch,'fetch_quota',lambda *args,**kwargs:AVAILABLE)
    now=[100.0]
    monkeypatch.setattr(watch.time,'time',lambda:now[0])
    class OneWait:
        def __init__(self): self.waits=[]
        def is_set(self): return bool(self.waits)
        def wait(self,seconds): self.waits.append(seconds); now[0]+=seconds

    worker=OneWait()
    watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(target,),state=state,poll_seconds=60,profile='/profile'),worker)
    assert calls==[(False,True)]
    assert worker.waits==[next_wait]
    assert state.goal_continuations[target.key]['state']==expected_state
    assert state.completed_actions[target.key]==['prompt']


def test_cli_can_disable_native_recovery_and_describes_it(monkeypatch, capsys):
    from recharge_ai_task import cli
    from recharge_ai_task.config import AppConfig
    AppConfig(goal_mode=True).save()
    configs = []
    monkeypatch.setattr(cli, "run_desktop_watch", lambda config: configs.append(config) or 0)
    assert cli.main(["watch", "--no-goal"]) == 0
    assert not configs[-1].goal_mode
    assert cli.main(["watch", "--goal"]) == 0
    assert configs[-1].goal_mode
    with pytest.raises(SystemExit) as stopped:
        cli.main(["watch", "--help"])
    assert stopped.value.code == 0
    help_text = capsys.readouterr().out
    assert "native recovery" in help_text and "--no-goal" in help_text


def test_failed_startup_goal_check_retries_without_signalling_unknown_targets(monkeypatch):
    checks = [0]
    sent, waits = [], []
    def candidates(_, **kwargs):
        checks[0] += 1
        return (set(), ["Temporarily unavailable"]) if checks[0] == 1 else ({B.key}, [])
    monkeypatch.setattr(watch, "discover_codex", lambda _: "codex")
    monkeypatch.setattr(watch, "fetch_quota", lambda _: AVAILABLE)
    monkeypatch.setattr(watch, "quota_stopped_targets", candidates)
    monkeypatch.setattr(watch, "recover_target", lambda target, text, **_: sent.append(target.id) or DeliveryResult(target, True, "Verified"))
    class Stop:
        def is_set(self): return len(waits) >= 2
        def wait(self, seconds): waits.append(seconds)
    watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(A, B), goal_mode=True, grace_seconds=0), Stop())
    assert checks == [2] and sent == ["b"]


@pytest.mark.parametrize("grace", [0, 10])
def test_early_reset_uses_observed_recovery_not_old_forecast(monkeypatch, grace):
    blocked = replace(BLOCKED, primary=RateWindow(100,300,10000))
    available = replace(blocked,primary=RateWindow(1,300,10000),rate_limit_reached=False)
    sent, waits = run_snapshots(monkeypatch,[blocked,available,available,available],grace=grace)
    assert len(sent)==1 and sent[0][2]==130+grace
    assert waits[0]==30


def test_added_credits_allow_recovery_with_full_included_window(monkeypatch):
    ready=replace(BLOCKED,primary=RateWindow(100,300,10000),rate_limit_reached=False,has_credits=True)
    sent,_=run_snapshots(monkeypatch,[replace(ready,has_credits=False,rate_limit_reached=True),ready,ready])
    assert len(sent)==1 and sent[0][2]==130


def test_flag_only_limit_arms_message_recovery(monkeypatch):
    blocked=replace(BLOCKED,primary=RateWindow(50,300,10000))
    ready=replace(blocked,rate_limit_reached=False)
    sent,_=run_snapshots(monkeypatch,[blocked,ready,ready])
    assert len(sent)==1


def test_second_exhaustion_after_refill_can_keep_the_reset_id(monkeypatch):
    blocked=replace(BLOCKED,primary=RateWindow(100,300,10000))
    ready=replace(blocked,primary=RateWindow(1,300,10000),rate_limit_reached=False)
    sent,_=run_snapshots(monkeypatch,[blocked,ready,ready,blocked,blocked,ready,ready])
    assert len(sent)==2


def test_reexhaustion_during_grace_restarts_grace_from_latest_recovery(monkeypatch):
    blocked=replace(BLOCKED,primary=RateWindow(100,300,10000))
    ready=replace(blocked,primary=RateWindow(1,300,10000),rate_limit_reached=False)
    state=watch.WatchState()
    sent,_=run_snapshots(monkeypatch,[blocked,ready,blocked,ready,ready],grace=10,state=state)
    assert len(sent)==1 and sent[0][2]==180
    assert state.recovered_at==170


def test_pending_action_counts_exclude_delivered_recipients(monkeypatch):
    a = replace(A, send_prompt=True, send_goal=False)
    b = replace(B, send_prompt=False, send_goal=True)
    c = replace(A, id="c", send_prompt=True, send_goal=True)
    state = watch.WatchState(startup_checked=True, pending=True, delivered={a.key})
    run_snapshots(monkeypatch, [RuntimeError("offline")], selected=(a,b,c), state=state)
    assert state.progress["pending_recipients"] == 2
    assert state.progress["pending_messages"] == 1
    assert state.progress["pending_goals"] == 2


def test_reset_between_polls_near_limit_sends_after_grace(monkeypatch):
    # A configured poll can miss 100% before the reset entirely.
    near = replace(AVAILABLE, primary=RateWindow(98, 300, 105))
    reset = replace(AVAILABLE, primary=RateWindow(0, 300, 500))
    sent, _ = run_snapshots(monkeypatch, [near, reset, reset], grace=10)
    assert len(sent) == 1 and sent[0][2] == 140


def test_early_refill_near_limit_without_observed_full_snapshot(monkeypatch):
    near = replace(AVAILABLE, primary=RateWindow(99, 300, 10000))
    refill = replace(near, primary=RateWindow(5, 300, 10000))
    sent, _ = run_snapshots(monkeypatch, [near, refill, refill])
    assert len(sent) == 1 and sent[0][2] == 130


def test_small_quota_correction_does_not_trigger_recovery(monkeypatch):
    near = replace(AVAILABLE, primary=RateWindow(96, 300, 10000))
    correction = replace(near, primary=RateWindow(94, 300, 10000))
    sent, _ = run_snapshots(monkeypatch, [near, correction])
    assert not sent


def test_worker_retries_only_message_after_verified_goal_success(monkeypatch):
    from recharge_ai_task import target_delivery as delivery
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.delivery_policy import UsageLedger
    target = replace(A, send_prompt=True, send_goal=True)
    AppConfig(goal_limit=1, prompt_limit=1).save()
    activations, prompts = [], []
    def recover(t, text, **kwargs):
        kwargs['actions'].perform('goal', lambda: activations.append(t.id))
        kwargs['actions'].confirm_goal()
        def fail():
            raise RuntimeError('Prompt rejected after Goal activation')
        try:
            kwargs['actions'].perform('prompt', fail)
        except RuntimeError as exc:
            return DeliveryResult(t, False, str(exc))
    monkeypatch.setattr(delivery, 'recover_target', recover)
    monkeypatch.setattr(delivery, '_send_thread', lambda t, text: prompts.append((t.id,text)))
    run_snapshots(monkeypatch, [BLOCKED, AVAILABLE, AVAILABLE], selected=(target,))
    assert activations == ['a'] and prompts == [('a','Continue, and ping subagents if needed.')]
    usage = UsageLedger().snapshot()
    assert usage[(target.key,'goal')].used == usage[(target.key,'prompt')].used == 1


def test_checkpoint_preserves_recovery_and_prevents_duplicate_after_restart(monkeypatch):
    from recharge_ai_task import watch_state
    from recharge_ai_task.config import AppConfig
    config = AppConfig(desktop_targets=[A.to_dict()])
    path = watch_state.state_path(config)
    state = watch.WatchState()
    run_snapshots(monkeypatch, [BLOCKED], state=state)
    watch_state.save(path,state)
    restored = watch_state.load(path)
    sent, _ = run_snapshots(monkeypatch, [AVAILABLE], state=restored)
    assert len(sent) == 1
    watch_state.save(path,restored)
    sent, _ = run_snapshots(monkeypatch, [AVAILABLE], state=watch_state.load(path))
    assert not sent


def test_one_stale_near_limit_snapshot_does_not_replay_a_refill(monkeypatch):
    near = replace(AVAILABLE, primary=RateWindow(99,300,10000))
    refill = replace(near, primary=RateWindow(5,300,10000))
    sent,_ = run_snapshots(monkeypatch,[near,refill,near,refill,refill])
    assert len(sent)==1
    sent,_ = run_snapshots(monkeypatch,[near,refill,near,near,refill])
    assert len(sent)==2


def test_restored_in_flight_recipient_is_reported_uncertain_not_replayed(monkeypatch):
    from recharge_ai_task import watch_state
    from recharge_ai_task.activity import ActivityLog
    from recharge_ai_task.config import AppConfig
    path=watch_state.state_path(AppConfig(desktop_targets=[A.to_dict()]))
    state=watch.WatchState(startup_checked=True,pending=True,in_flight=(A.key,A.title))
    watch_state.save(path,state)
    restored=watch_state.load(path)
    sent,_=run_snapshots(monkeypatch,[AVAILABLE],state=restored)
    assert not sent and A.key in restored.delivered
    assert ActivityLog().read()[-1]['status']=='uncertain'


def test_pending_counts_respect_remaining_allowances(monkeypatch):
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task.delivery_policy import UsageLedger
    target=replace(A,send_prompt=True,send_goal=False)
    AppConfig(prompt_limit=1).save()
    ledger=UsageLedger()
    attempt=ledger.reserve(target.key,'prompt',1);ledger.finish(attempt,'sent')
    state=watch.WatchState(startup_checked=True,pending=True)
    run_snapshots(monkeypatch,[RuntimeError('offline')],selected=(target,),state=state)
    assert state.progress['pending_recipients']==0
    assert state.progress['pending_messages']==0
    assert state.progress['selected_recipients']==0


def test_one_use_custom_does_not_replay_when_worker_restarts(monkeypatch):
    from recharge_ai_task.config import AppConfig
    from recharge_ai_task import target_delivery
    target=replace(A,send_prompt=True,send_goal=False,custom_prompt='Use once',custom_prompt_once='once-token')
    AppConfig(continue_prompt='Default',desktop_targets=[target.to_dict()]).save()
    sent=[]
    monkeypatch.setattr(target_delivery,'_send_thread',lambda t,text:sent.append(text))
    # Simulate completion during a prior recovery, then restart with a stale target.
    assert target_delivery.send_signals([target],'Default')[0].success
    state=watch.WatchState(startup_checked=True,pending=False,delivered={target.key})
    run_snapshots(monkeypatch,[AVAILABLE],selected=(target,),state=state)
    assert sent==['Use once']
    assert AppConfig.load().targets()[0].custom_prompt is None


@pytest.mark.parametrize('percent',[0,85,98,100])
@pytest.mark.parametrize('poll',[7,45])
def test_configured_polling_interval_is_not_adaptively_shortened(monkeypatch,percent,poll):
    from recharge_ai_task.quota import quota_from_snapshot
    quota=replace(AVAILABLE,primary=RateWindow(percent,300,10000),rate_limit_reached=percent>=100)
    state=watch.WatchState()
    _,waits=run_snapshots(monkeypatch,[quota,quota],state=state,poll=poll)
    assert waits==[poll,poll]
    assert state.progress['poll_seconds']==poll
    assert state.progress['checked_at']==100+poll
    assert state.progress['next_check_at']==100+2*poll
    assert quota_from_snapshot(state.progress['quota_snapshot'])==quota


@pytest.mark.parametrize('poll',[7,45])
def test_quota_read_failure_retries_at_configured_interval(monkeypatch,poll):
    state=watch.WatchState()
    _,waits=run_snapshots(monkeypatch,[RuntimeError('offline'),RuntimeError('offline')],state=state,poll=poll)
    assert waits==[poll,poll]
    assert state.progress['next_check_at']==100+2*poll
    assert state.progress['quota_snapshot'] is None and state.progress['quota_error']=='offline'


def test_watch_counts_message_when_selected_goal_allowance_is_spent(monkeypatch):
    from recharge_ai_task.config import AppConfig
    target = replace(A, send_prompt=True, send_goal=True, goal_limit=0)
    AppConfig().save()
    state = watch.WatchState(startup_checked=True, pending=True)
    run_snapshots(monkeypatch, [RuntimeError('offline')], selected=(target,), state=state)
    assert state.progress['pending_messages'] == 1
    assert state.progress['pending_goals'] == 0


def test_single_codex_watch_profile_blocks_mismatched_thread(tmp_path, monkeypatch):
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    target_b = Target("thread", "chat-b", "Chat B", provider="codex", instance=str(profile_b), send_prompt=True, send_goal=False)
    fetched_homes = []
    sent = []

    def fake_fetch(_codex, timeout=15, codex_home=None):
        fetched_homes.append(codex_home)
        return AVAILABLE

    class Stop:
        waited = False
        def is_set(self): return self.waited
        def wait(self, _seconds): self.waited = True

    monkeypatch.setattr(watch, "discover_codex", lambda _path=None: "codex")
    monkeypatch.setattr(watch, "fetch_quota", fake_fetch)
    monkeypatch.setattr(watch, "send_signals", lambda targets, *a, **kw: sent.extend(t.id for t in targets))

    state = watch.WatchState(startup_checked=True, pending=True)
    cfg = watch.WatchConfig(
        provider="codex",
        profile=str(profile_a),
        desktop_targets=(target_b,),
        state=state,
        grace_seconds=0,
    )
    assert watch.run_desktop_watch(cfg, Stop()) == 0
    assert fetched_homes == [str(profile_a)]
    assert sent == []
    assert target_b.key in state.delivered


def test_desktop_watch_does_not_fallback_to_stale_targets_when_live_selection_empty(monkeypatch):
    from recharge_ai_task import followup_queue

    followup_calls = []
    sent = []

    class EmptySettings:
        continue_prompt = "Continue"

        def monitored_targets(self, _provider=None):
            return []

        def targets(self, _provider=None):
            return [A]

    class OneShotStop:
        waited = False

        def is_set(self):
            return self.waited

        def wait(self, _seconds):
            self.waited = True

    monkeypatch.setattr(watch, "discover_codex", lambda _path=None: "codex")
    monkeypatch.setattr(watch, "fetch_quota", lambda _codex: AVAILABLE)
    monkeypatch.setattr(followup_queue, "process_followups", lambda live, **_kw: followup_calls.append(tuple(live)) or [])
    monkeypatch.setattr(watch, "deliver_targets", lambda targets, *a, **kw: sent.extend(t.id for t in targets))

    # Follow-up loop must not receive stale startup targets.
    monitoring_state = watch.WatchState(startup_checked=True, pending=False)
    monitoring_cfg = watch.WatchConfig(
        desktop_targets=(A,),
        state=monitoring_state,
        grace_seconds=0,
        settings_provider=EmptySettings,
    )
    assert watch.run_desktop_watch(monitoring_cfg, OneShotStop()) == 0
    assert followup_calls == []

    # Quota-recovery delivery loop must skip target when live monitored selection is empty.
    delivery_state = watch.WatchState(startup_checked=True, pending=True)
    delivery_cfg = watch.WatchConfig(
        desktop_targets=(A,),
        state=delivery_state,
        grace_seconds=0,
        settings_provider=EmptySettings,
    )
    assert watch.run_desktop_watch(delivery_cfg, OneShotStop()) == 0
    assert sent == []
    assert A.key in delivery_state.delivered


@pytest.mark.parametrize("exc", [OSError("unreadable config"), ValueError("corrupt json")])
def test_desktop_watch_withholds_execution_when_live_settings_unreadable(monkeypatch, caplog, exc):
    from recharge_ai_task import followup_queue
    from recharge_ai_task.activity import ActivityLog

    followup_calls = []
    sent = []

    def broken_settings():
        raise exc

    class OneShotStop:
        waited = False

        def is_set(self):
            return self.waited

        def wait(self, _seconds):
            self.waited = True

    monkeypatch.setattr(watch, "discover_codex", lambda _path=None: "codex")
    monkeypatch.setattr(watch, "fetch_quota", lambda _codex: AVAILABLE)
    monkeypatch.setattr(followup_queue, "process_followups", lambda live, **_kw: followup_calls.append(tuple(live)) or [])
    monkeypatch.setattr(watch, "deliver_targets", lambda targets, *a, **kw: sent.extend(t.id for t in targets))

    with caplog.at_level("WARNING", logger="recharge-ai-task.watch"):
        monitoring_state = watch.WatchState(startup_checked=True, pending=False)
        monitoring_cfg = watch.WatchConfig(
            desktop_targets=(A,),
            state=monitoring_state,
            grace_seconds=0,
            settings_provider=broken_settings,
        )
        assert watch.run_desktop_watch(monitoring_cfg, OneShotStop()) == 0

        delivery_state = watch.WatchState(startup_checked=True, pending=True)
        delivery_cfg = watch.WatchConfig(
            desktop_targets=(A,),
            state=delivery_state,
            grace_seconds=0,
            settings_provider=broken_settings,
        )
        assert watch.run_desktop_watch(delivery_cfg, OneShotStop()) == 0

    assert followup_calls == []
    assert sent == []
    assert A.key not in delivery_state.delivered
    assert delivery_state.pending is True
    assert not [row for row in ActivityLog().read() if row["status"] == "failed"]
    assert "Could not load live targets" in caplog.text
    assert "Could not load live settings" in caplog.text


@pytest.mark.parametrize('goal_status,identity_change,attempts,deadline,expected,send_count', [
    ('active',False,0,200,'satisfied',0),
    ('usageLimited',True,0,200,'replaced',0),
    ('usageLimited',False,0,100,'expired',0),
    ('usageLimited',False,4,200,'retry_cap',1),
    ('paused',False,0,200,'paused_or_protected',0),
])
def test_due_goal_continuation_terminal_states(monkeypatch,goal_status,identity_change,attempts,deadline,expected,send_count):
    from recharge_ai_task import goal_control
    from recharge_ai_task.domain.outcomes import DeliveryOutcome
    target=Target('thread','chosen','Chat',instance='/profile',provider='codex',send_prompt=True,send_goal=True)
    goal={'threadId':'chosen','goalId':'g','objective':'Keep working','createdAt':10,
          'createdAtMs':10000,'tokenBudget':200,'status':goal_status}
    fingerprint={field:goal[field] for field in goal_control.GOAL_IDENTITY_FIELDS}
    if identity_change:
        goal['goalId']='replacement'
    record=watch._goal_continuation_record('/profile',fingerprint,90)
    record.update(next_at=100,deadline=deadline,attempts=attempts)
    state=watch.WatchState(goal_continuations={target.key:record},completed_actions={target.key:['prompt']})
    class Goals:
        def __init__(self,*args): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get(self,_): return dict(goal)
    monkeypatch.setattr(goal_control,'NativeGoals',Goals)
    calls=[]
    def send(targets,text,**kwargs):
        calls.append((targets[0].send_prompt,text))
        return [DeliveryResult(targets[0],outcome=DeliveryOutcome.ALREADY_SATISFIED)]
    monkeypatch.setattr(watch,'send_signals',send)
    watch.run_due_goal_continuations(100,state,watch.WatchConfig(provider='codex'),[target],lambda _:None,lambda:None)
    assert record['state']==expected
    assert len(calls)==send_count
    assert state.completed_actions[target.key]==(['goal','prompt'] if expected=='satisfied' else ['prompt'])
    assert watch._next_goal_continuation_at(state.goal_continuations) is None


def test_watch_does_not_retry_replacement_after_initial_goal_failure(monkeypatch):
    from recharge_ai_task import goal_control
    from recharge_ai_task.domain.outcomes import ActionOutcome, DeliveryOutcome
    target=Target('thread','chosen','Chat',instance='/profile',provider='codex',send_prompt=True,send_goal=True)
    goal={'threadId':'chosen','goalId':'original','objective':'Keep working','createdAt':10,
          'createdAtMs':10000,'tokenBudget':200,'status':'usageLimited'}
    class Goals:
        def __init__(self,*args): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get(self,_): return dict(goal)
    monkeypatch.setattr(goal_control,'NativeGoals',Goals)
    sends=[]
    def send(items,text,**kwargs):
        sends.append(kwargs['expected_goals'])
        goal['goalId']='replacement'
        return [DeliveryResult(items[0],action_outcomes=(
            ActionOutcome('goal',DeliveryOutcome.TEMPORARILY_WITHHELD,'focus lost'),
            ActionOutcome('prompt',DeliveryOutcome.ACCEPTED,'sent')))]
    monkeypatch.setattr(watch,'send_signals',send)
    monkeypatch.setattr(watch,'discover_codex',lambda _:'codex')
    monkeypatch.setattr(watch,'fetch_quota',lambda *a,**k:AVAILABLE)
    clock=[100.0]
    monkeypatch.setattr(watch.time,'time',lambda:clock[0])
    class Wait:
        def __init__(self): self.waits=0
        def is_set(self): return self.waits>=2
        def wait(self,seconds): self.waits+=1; clock[0]+=seconds
    state=watch.WatchState(startup_checked=True,pending=True,seen_resets={(300,100)})
    watch.run_desktop_watch(watch.WatchConfig(desktop_targets=(target,),state=state,poll_seconds=60,profile='/profile'),Wait())
    assert len(sends)==1 and sends[0][target.key]['goalId']=='original'
    assert state.goal_continuations[target.key]['state']=='replaced'
    assert state.completed_actions[target.key]==['prompt']


def test_goal_continuation_settings_read_failure_is_bounded(monkeypatch):
    from recharge_ai_task.goal_control import GOAL_IDENTITY_FIELDS
    target = Target('thread', 'chosen', 'Chat', instance='/profile', send_goal=True, send_prompt=True)
    record = watch._goal_continuation_record('/profile', {field: field for field in GOAL_IDENTITY_FIELDS}, 100)
    state = watch.WatchState(goal_continuations={target.key: record}, completed_actions={target.key: ['prompt']})
    config = watch.WatchConfig(settings_provider=lambda: (_ for _ in ()).throw(OSError('unreadable')))
    monkeypatch.setattr(watch, 'send_signals', lambda *args, **kwargs: pytest.fail('must not send'))
    for due in (105, 115, 135, 165, 195, 220):
        watch.run_due_goal_continuations(due, state, config, [target], lambda _: None, lambda: None)
    assert record['state'] == 'retry_cap' and record['attempts'] == 5
    assert watch._next_goal_continuation_at(state.goal_continuations) is None
    assert state.completed_actions[target.key] == ['prompt']


def test_goal_continuation_bad_read_failure_counter_does_not_crash(monkeypatch):
    from recharge_ai_task import goal_control
    goal = {field: field for field in goal_control.GOAL_IDENTITY_FIELDS}
    goal['status'] = 'usageLimited'
    target = Target('thread', 'chosen', 'Chat', instance='/profile', send_goal=True, send_prompt=True)
    record = watch._goal_continuation_record('/profile', goal, 100)
    record['read_failures'] = 'invalid'
    state = watch.WatchState(goal_continuations={target.key: record}, completed_actions={target.key: ['prompt']})
    reads = []
    class Goals:
        def __init__(self, *_): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def get(self, _):
            reads.append(1)
            if len(reads) > 1: raise OSError('unavailable')
            return goal
    monkeypatch.setattr(goal_control, 'NativeGoals', Goals)
    monkeypatch.setattr(watch, 'send_signals', lambda items, *_args, **_kwargs:
        [DeliveryResult(items[0], outcome=DeliveryOutcome.ALREADY_SATISFIED)])
    watch.run_due_goal_continuations(105, state, watch.WatchConfig(), [target], lambda _: None, lambda: None)
    assert record['read_failures'] == 1 and record['attempts'] == 1
    assert record['next_at'] == 115 and state.completed_actions[target.key] == ['prompt']


@pytest.mark.parametrize('bad_field,value,expected', [('deadline', 100, 'expired'), ('deadline', float('nan'), 'invalid')])
def test_goal_continuation_settings_failure_checks_deadline_and_state(bad_field, value, expected):
    from recharge_ai_task.goal_control import GOAL_IDENTITY_FIELDS
    target = Target('thread', 'chosen', 'Chat', instance='/profile', send_goal=True, send_prompt=True)
    record = watch._goal_continuation_record('/profile', {field: field for field in GOAL_IDENTITY_FIELDS}, 100)
    record[bad_field] = value
    state = watch.WatchState(goal_continuations={target.key: record}, completed_actions={target.key: ['prompt']})
    config = watch.WatchConfig(settings_provider=lambda: (_ for _ in ()).throw(OSError('unreadable')))
    watch.run_due_goal_continuations(105, state, config, [target], lambda _: None, lambda: None)
    assert record['state'] == expected
    assert watch._next_goal_continuation_at(state.goal_continuations) is None
    assert state.completed_actions[target.key] == ['prompt']
