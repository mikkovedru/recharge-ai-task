"""Quota-reset confirmation is separate from receiving a provider answer."""

import subprocess
import time

import pytest

from recharge_ai_task import ping_delivery as pd
from recharge_ai_task.activity import ActivityLog, display_event
from recharge_ai_task.config import AppConfig
from recharge_ai_task.pings import PingConfig
from recharge_ai_task.quota import Quota, RateWindow


def response(*args, **kwargs):
    return subprocess.CompletedProcess([], 0, '{"result":"ok"}', '')


@pytest.mark.parametrize('state', ['future', 'unstarted', 'expired', 'due', 'missing', 'wrong-window', 'disabled'])
def test_ping_logs_reset_confirmation_only_for_a_matching_future_timer(monkeypatch, state):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    now = int(time.time())
    reset = now + 3600 if state in {'future', 'wrong-window', 'disabled'} else 0 if state == 'unstarted' else now if state == 'due' else now - 1
    quota = None if state == 'missing' else Quota('test', RateWindow(1, 300 if state == 'wrong-window' else 10080, reset, disabled=state == 'disabled'), None, False)
    result = pd.send_ping(PingConfig(id='reset', provider='claude', model='haiku', mode='auto_weekly'), AppConfig(),
                          runner=response, quota_fetcher=lambda *args: quota)
    assert result.ok and result.reply == 'ok'
    assert result.timer_started == (state == 'future')
    events = ActivityLog().read()
    assert [row['action'] for row in events] == ['ping', 'ping_reply', 'ping_reset']
    assert display_event(events[1])[1] == 'success'
    text, color = display_event(events[-1])
    assert color == ('success' if state == 'future' else 'error')
    assert ('Reset timer confirmed' if state == 'future' else 'Reset not confirmed') in text
    assert events[-1]['source'] == 'automatic' and events[-1]['provider'] == 'claude'
    if state == 'future':
        assert result.quota_resets_at == reset and 'next reset' in text


@pytest.mark.parametrize('verify,provider,explanation', [
    (False, 'claude', 'verification is disabled'),
    (True, 'gemini', 'does not expose a shared quota timer'),
])
def test_unavailable_reset_verification_is_red_while_reply_stays_green(monkeypatch, verify, provider, explanation):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/provider')
    result = pd.send_ping(PingConfig(id='unverified', provider=provider, model='test'), AppConfig(),
                          source='manual', runner=response, verify_quota=verify,
                          quota_fetcher=lambda *args: pytest.fail('Unsupported verification attempted'))
    assert result.ok and not result.timer_started
    events = ActivityLog().read()
    assert display_event(events[1])[1] == 'success'
    assert display_event(events[-1])[1] == 'error' and explanation in events[-1]['detail']
    assert events[-1]['source'] == 'manual'


def test_ping_reset_does_not_confirm_a_different_antigravity_pool(monkeypatch):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/agy')
    quota = Quota('test', RateWindow(1, 10080, int(time.time()) + 3600, group='Gemini'), None, False)
    ping = PingConfig(id='pool', provider='antigravity', model='haiku', mode='auto_weekly', quota_group='Claude/GPT')
    result = pd.send_ping(ping, AppConfig(), runner=response, quota_fetcher=lambda *args: quota)
    assert result.ok and not result.timer_started
    reset = ActivityLog().read()[-1]
    assert reset['action'] == 'ping_reset' and display_event(reset)[1] == 'error'


def test_failed_ping_logs_reset_denial_without_fetching_quota(monkeypatch):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    result = pd.send_ping(PingConfig(id='failed', provider='claude', model='haiku'), AppConfig(),
                          runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 1, '', 'Authentication failed'),
                          quota_fetcher=lambda *args: pytest.fail('Failed delivery fetched quota'))
    assert not result.ok
    ping, reset = ActivityLog().read()
    assert display_event(ping)[1] == display_event(reset)[1] == 'error'
    assert 'no successful ping answer' in reset['detail']


def test_disabling_ping_history_also_suppresses_reply_and_reset_rows(monkeypatch):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    result = pd.send_ping(PingConfig(id='quiet', provider='claude', model='haiku'), AppConfig(),
                          runner=response, verify_quota=False, record_log=False)
    assert result.ok and not ActivityLog().read()
