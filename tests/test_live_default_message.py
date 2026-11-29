"""Live default/custom snapshots preserve messages, one-use claims and cycles."""
from recharge_ai_task import watch
from recharge_ai_task.config import AppConfig
from recharge_ai_task.quota import Quota, RateWindow
from recharge_ai_task.targets import Target
from recharge_ai_task.target_delivery import DeliveryResult


def test_pending_retry_uses_latest_saved_default_in_same_worker(monkeypatch):
    target = Target('thread', 'chat', 'Chat', send_prompt=True, send_goal=False)
    AppConfig(continue_prompt='First draft', desktop_targets=[target.to_dict()]).save()
    monkeypatch.setattr(watch, 'discover_codex', lambda _: 'fixture')
    monkeypatch.setattr(watch, 'fetch_quota', lambda _: Quota('fixture', RateWindow(0, 300, 9999999999), None, False))
    sent = []
    def send(targets, text, **kwargs):
        sent.append(text)
        return [DeliveryResult(targets[0], len(sent) == 2, 'fixture')]
    monkeypatch.setattr(watch, 'send_signals', send)
    class Stop:
        def is_set(self): return len(sent) >= 2
        def wait(self, seconds):
            config = AppConfig.load()
            config.continue_prompt = 'Final saved message'
            config.save()
    state = watch.WatchState(startup_checked=True, pending=True)
    config = watch.WatchConfig(desktop_targets=(target,), state=state, grace_seconds=0,
        continue_prompt='Obsolete startup text', settings_provider=AppConfig.load)
    assert watch.run_desktop_watch(config, Stop()) == 0
    assert sent == ['First draft', 'Final saved message']
    assert target.key in state.delivered


def _run_pending(monkeypatch, target, *, on_wait=None, max_waits=3, state=None):
    monkeypatch.setattr(watch, 'discover_codex', lambda _: 'fixture')
    monkeypatch.setattr(watch, 'fetch_quota', lambda _: Quota('fixture', RateWindow(0, 300, 9999999999), None, False))
    state = state or watch.WatchState(startup_checked=True, pending=True)
    class Stop:
        waits = 0
        def is_set(self): return self.waits >= max_waits or not state.pending
        def wait(self, seconds):
            self.waits += 1
            if on_wait and state.pending:
                on_wait(self.waits, state)
    config = watch.WatchConfig(desktop_targets=(target,), state=state, grace_seconds=0,
        continue_prompt='startup default', settings_provider=AppConfig.load)
    assert watch.run_desktop_watch(config, Stop()) == 0
    return state


def _save_target(target, default='Default'):
    AppConfig(continue_prompt=default, desktop_targets=[target.to_dict()]).save()


def test_live_custom_then_inherited_message_uses_current_saved_settings(monkeypatch):
    from dataclasses import replace
    from recharge_ai_task import target_delivery as delivery
    from recharge_ai_task.delivery_policy import UsageLedger
    target = Target('thread', 'custom', 'Chat', send_prompt=True, send_goal=False, custom_prompt='Old')
    _save_target(replace(target, custom_prompt='New custom'))
    sent = []
    monkeypatch.setattr(delivery, '_send_thread', lambda t, text: sent.append(text))
    _run_pending(monkeypatch, target)
    _save_target(replace(target, custom_prompt=None), 'New default')
    _run_pending(monkeypatch, target)
    assert sent == ['New custom', 'New default']
    assert UsageLedger().usage(target.key, 'prompt').used == 2


def test_one_use_message_and_rearmed_token_survive_inflight_edit(monkeypatch):
    from dataclasses import replace
    from recharge_ai_task import target_delivery as delivery
    from recharge_ai_task.delivery_policy import UsageLedger
    target = Target('thread', 'once', 'Chat', send_prompt=True, send_goal=False,
        custom_prompt='First', custom_prompt_once='first-token')
    _save_target(target, 'Old default')
    sent = []
    def deliver(t, text):
        sent.append(text)
        if len(sent) == 1:
            _save_target(replace(target, custom_prompt='Second', custom_prompt_once='second-token'), 'Latest default')
    monkeypatch.setattr(delivery, '_send_thread', deliver)
    _run_pending(monkeypatch, target)
    _run_pending(monkeypatch, target)
    _run_pending(monkeypatch, target)
    assert sent == ['First', 'Second', 'Latest default']
    ledger = UsageLedger()
    assert ledger.once_state(target.key, 'first-token') == 'sent'
    assert ledger.once_state(target.key, 'second-token') == 'sent'
    assert ledger.usage(target.key, 'prompt').used == 3


def test_blank_drafts_wait_for_valid_text_without_losing_cycle(monkeypatch):
    from dataclasses import replace
    from recharge_ai_task import target_delivery as delivery
    from recharge_ai_task.delivery_policy import UsageLedger
    sent = []
    monkeypatch.setattr(delivery, '_send_thread', lambda t, text: sent.append((t.id, text)))
    for custom in (None, ''):
        target = Target('thread', 'blank-' + str(custom), 'Chat', send_prompt=True, send_goal=False, custom_prompt=custom)
        _save_target(target, '')
        def edit(wait, state):
            assert state.pending and target.key not in state.delivered
            assert not UsageLedger().usage(target.key, 'prompt').used
            _save_target(replace(target, custom_prompt='Filled' if custom is not None else None), 'Filled')
        state = _run_pending(monkeypatch, target, on_wait=edit)
        assert target.key in state.delivered and not state.pending
    assert sent == [('blank-None', 'Filled'), ('blank-', 'Filled')]


def test_live_message_does_not_adopt_changed_routing_or_actions(monkeypatch):
    from dataclasses import replace
    from recharge_ai_task import target_delivery as delivery
    target = Target('thread', 'routing', 'Chat', endpoint='original', send_prompt=True, send_goal=False, prompt_limit=-1)
    _save_target(replace(target, endpoint='changed', send_goal=True, prompt_limit=0, custom_prompt='Updated'))
    sent = []
    monkeypatch.setattr(delivery, '_send_thread', lambda t, text: sent.append((t.endpoint, t.signal_actions(), t.prompt_limit, text)))
    monkeypatch.setattr(delivery, 'recover_target', lambda *a, **k: (_ for _ in ()).throw(AssertionError('unexpected goal')))
    _run_pending(monkeypatch, target)
    assert sent == [('original', (True, False), -1, 'Updated')]


def test_completed_goal_is_not_retried_when_prompt_is_edited(monkeypatch):
    from dataclasses import replace
    from recharge_ai_task import target_delivery as delivery
    target = Target('thread', 'goal', 'Chat', send_prompt=True, send_goal=True)
    _save_target(target, 'Before')
    goals, sent = [], []
    def recover(t, text, **kwargs):
        kwargs['actions'].perform('goal', lambda: goals.append('goal'))
        kwargs['actions'].confirm_goal()
        kwargs['actions'].perform('prompt', lambda: delivery.DeliveryResult(t, False, 'temporary failure'))
        return delivery.DeliveryResult(t, False, 'temporary failure')
    monkeypatch.setattr(delivery, 'recover_target', recover)
    monkeypatch.setattr(delivery, '_send_thread', lambda t, text: sent.append(text))
    def edit(wait, state):
        assert state.completed_actions[target.key] == ['goal']
        _save_target(replace(target, custom_prompt='After'))
    _run_pending(monkeypatch, target, on_wait=edit)
    assert goals == ['goal'] and sent == ['After']


def test_empty_message_does_not_block_goal_when_prompt_allowance_is_zero(monkeypatch):
    from recharge_ai_task import target_delivery as delivery
    from recharge_ai_task.delivery_policy import UsageLedger
    target = Target('thread', 'goal-only', 'Chat', send_prompt=True, send_goal=True, prompt_limit=0)
    _save_target(target, '')
    goals = []
    def recover(t, text, **kwargs):
        assert not kwargs['send_prompt']
        kwargs['actions'].perform('goal', lambda: goals.append('goal'))
        kwargs['actions'].confirm_goal()
        return delivery.DeliveryResult(t, True, 'Goal activated')
    monkeypatch.setattr(delivery, 'recover_target', recover)
    state = _run_pending(monkeypatch, target)
    assert goals == ['goal'] and target.key in state.delivered
    assert UsageLedger().usage(target.key, 'prompt').used == 0



def test_concurrent_one_use_claim_with_blank_fallback_keeps_cycle_pending(monkeypatch):
    from recharge_ai_task import target_delivery as delivery
    from recharge_ai_task.delivery_policy import UsageLedger
    target = Target('thread', 'concurrent-once', 'Chat', send_prompt=True, send_goal=False,
        custom_prompt='Single custom', custom_prompt_once='shared-token')
    _save_target(target, '')
    sent = []
    monkeypatch.setattr(delivery, '_send_thread', lambda t, text: sent.append(text))
    reserve = UsageLedger.reserve_prompt
    def competing_claim(ledger, t, limit, message, default):
        # A second sender takes the one-use token after message preflight but
        # before this sender's atomic reservation. Its fallback is still blank.
        if ledger.once_state(t.key, t.custom_prompt_once) is None:
            attempt, other_text = reserve(ledger, t, limit, message, default)
            assert other_text == 'Single custom'
            ledger.finish(attempt, 'sent')
        return reserve(ledger, t, limit, message, default)
    monkeypatch.setattr(UsageLedger, 'reserve_prompt', competing_claim)
    def complete_draft(wait, state):
        assert state.pending and target.key not in state.delivered and not sent
        _save_target(target, 'Valid fallback')
    state = _run_pending(monkeypatch, target, on_wait=complete_draft)
    assert sent == ['Valid fallback'] and not state.pending
    assert UsageLedger().usage(target.key, 'prompt').used == 2
