from recharge_ai_task import manual_goal_continuation as manual
from recharge_ai_task.domain.outcomes import ActionOutcome, DeliveryOutcome
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target


def test_manual_goal_continuation_schedules_only_confirmed_message_after_definite_goal_failure(monkeypatch):
    target = Target('thread', 'chosen', 'Chat', instance='/profile', provider='codex', send_prompt=True, send_goal=True)
    fingerprint = {'goalId': 'original'}
    result = DeliveryResult(target, prompt_accepted_at=100, action_outcomes=(
        ActionOutcome('goal', DeliveryOutcome.TEMPORARILY_WITHHELD, 'before activation'),
        ActionOutcome('prompt', DeliveryOutcome.ACCEPTED, 'sent'),
    ))
    started = []
    class Thread:
        def __init__(self, *, target, daemon):
            assert daemon
            self.target = target
        def start(self): started.append(self.target)
    monkeypatch.setattr(manual.threading, 'Thread', Thread)
    worker = manual.ManualGoalContinuations([target], {target.key: fingerprint}, [result], lambda: [target]).start()
    assert len(started) == 1
    assert worker._state.goal_continuations[target.key]['fingerprint'] == fingerprint
    assert worker._state.goal_continuations[target.key]['deadline'] == 220
    worker.cancel()
    started[0]()
    assert worker._stop.is_set()


def test_manual_goal_continuation_rejects_uncertain_goal_or_message(monkeypatch):
    target = Target('thread', 'chosen', 'Chat', instance='/profile', provider='codex', send_prompt=True, send_goal=True)
    monkeypatch.setattr(manual.threading, 'Thread', lambda **_: (_ for _ in ()).throw(AssertionError('worker must not start')))
    for goal, prompt in ((DeliveryOutcome.UNCERTAIN, DeliveryOutcome.ACCEPTED),
                         (DeliveryOutcome.TEMPORARILY_WITHHELD, DeliveryOutcome.UNCERTAIN)):
        result = DeliveryResult(target, action_outcomes=(ActionOutcome('goal', goal, ''), ActionOutcome('prompt', prompt, '')))
        worker = manual.ManualGoalContinuations([target], {target.key: {'goalId': 'g'}}, [result], lambda: [target]).start()
        assert not worker._state.goal_continuations


def test_manual_cancellation_during_attempt_stops_followups_and_status_runs_in_worker(monkeypatch):
    import threading
    import time
    target = Target('thread', 'chosen', 'Chat', instance='/profile', provider='codex', send_prompt=True, send_goal=True)
    result = DeliveryResult(target, prompt_accepted_at=time.time()-5, action_outcomes=(
        ActionOutcome('goal', DeliveryOutcome.TEMPORARILY_WITHHELD, ''),
        ActionOutcome('prompt', DeliveryOutcome.ACCEPTED, ''),
    ))
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    callback_threads = []
    def run(now, state, config, live, status, checkpoint):
        entered.set()
        assert release.wait(5)
        status('finished attempt')
        finished.set()
    monkeypatch.setattr(manual, 'run_due_goal_continuations', run)
    worker = manual.ManualGoalContinuations([target], {target.key: {'goalId': 'g'}}, [result],
        lambda: [target], lambda _: callback_threads.append(threading.current_thread())).start()
    assert entered.wait(5)
    worker.cancel()
    release.set()
    assert finished.wait(5)
    assert callback_threads and callback_threads[0] is not threading.current_thread()
    assert worker._stop.is_set()
