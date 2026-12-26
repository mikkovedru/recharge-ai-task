"""Provider answers and delivery errors in shared quota-ping history."""

import json
import subprocess

import pytest

from recharge_ai_task import ping_delivery as pd
from recharge_ai_task.activity import ActivityLog, display_event
from recharge_ai_task.config import AppConfig
from recharge_ai_task.pings import PingConfig


@pytest.mark.parametrize('provider,output,expected', [
    ('codex', 'ok\n', 'ok'),
    ('codex', '{"answer":"ok"}', '{"answer":"ok"}'),
    ('claude', '{"result":"ok"}', 'ok'),
    ('claude', '{"type":"assistant","message":{"role":"assistant","content":[{"type":"thinking","thinking":"private"},{"type":"text","text":"ok"}]}}', 'ok'),
    ('muse', '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}', 'ok'),
    ('gemini', '\n'.join(json.dumps(value) for value in [
        {'type': 'init', 'session_id': 'not-an-answer'},
        {'type': 'message', 'role': 'user', 'content': 'not-an-answer'},
        {'type': 'message', 'role': 'assistant', 'content': 'o', 'delta': True},
        {'type': 'message', 'role': 'assistant', 'content': 'k', 'delta': True},
        {'type': 'result', 'status': 'success'},
    ]), 'ok'),
    ('antigravity', '{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}', 'ok'),
    ('opencode', '{"type":"text","part":{"type":"text","text":"ok"}}', 'ok'),
    ('claude', '{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}\n{"type":"result","result":"ok"}', 'ok'),
])
def test_ping_reply_parser_reads_answers_without_metadata_or_duplicate_final(provider, output, expected):
    assert pd._extract_ping_reply(provider, output) == expected


@pytest.mark.parametrize('source', ['manual', 'automatic'])
def test_ping_reply_is_persisted_and_displayed_green(monkeypatch, source):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    answer = 'ok <received>\nSecond line'
    ping = PingConfig(id='reply', provider='claude', model='haiku')
    result = pd.send_ping(ping, AppConfig(), source=source, verify_quota=False,
                          runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 0, json.dumps({'result': answer}), ''))
    assert result.ok and result.reply == answer
    events = ActivityLog().read()
    assert [row['action'] for row in events] == ['ping', 'ping_reply', 'ping_reset']
    reply = events[1]
    text, level = display_event(reply)
    assert level == 'success' and display_event(events[0])[1] == 'success'
    assert 'Ping reply: accepted' in text and 'Reply text: ' + answer in text
    assert reply['source'] == source and reply['provider'] == 'claude'
    assert events[0]['message'] == ping.message


@pytest.mark.parametrize('output', ['', '  \n', '{"type":"init","session_id":"not-an-answer"}',
                                     '{"type":"message","role":"user","content":"echo"}',
                                     '{"type":"result","status":"success"}', '{broken-json'])
def test_missing_ping_answer_is_red_without_retry_or_quota_verification(monkeypatch, output):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/gemini')
    calls = []
    def run(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess([], 0, output, '')
    result = pd.send_ping(PingConfig(id='missing', provider='gemini'), AppConfig(), runner=run,
                          quota_fetcher=lambda *args: pytest.fail('Verified quota without a reply'))
    assert not result.ok and 'No answer received' in result.detail
    assert len(calls) == 1
    event, reset = ActivityLog().read()
    assert reset['action'] == 'ping_reset' and display_event(reset)[1] == 'error'
    assert display_event(event)[1] == 'error'
    assert 'No answer received' in display_event(event)[0]


def test_provider_error_is_red_even_when_output_contains_an_answer(monkeypatch):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    output = json.dumps({'is_error': True, 'result': 'quota exceeded'})
    result = pd.send_ping(PingConfig(id='error', provider='claude', model='haiku'), AppConfig(), verify_quota=False,
                          runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 0, output, ''))
    assert not result.ok and not result.reply
    event, reset = ActivityLog().read()
    assert reset['action'] == 'ping_reset' and display_event(reset)[1] == 'error'
    assert display_event(event)[1] == 'error' and 'quota exceeded' in event['detail']


@pytest.mark.parametrize('privacy', ['minimal', 'standard'])
def test_ping_answers_use_existing_privacy_and_secret_redaction(monkeypatch, privacy):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    AppConfig(log_privacy_level=privacy).save()
    secret = 'sk-' + 'x' * 24
    output = json.dumps({'result': 'ok\n' + secret})
    result = pd.send_ping(PingConfig(id='private', provider='claude', model='haiku'), verify_quota=False,
                          runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 0, output, ''))
    assert result.ok
    reply = next(row for row in ActivityLog().read() if row['action'] == 'ping_reply')
    assert secret not in reply['message']
    assert '[redacted:' in reply['message'] if privacy == 'minimal' else '[REDACTED:api_key]' in reply['message']
