"""Verify ping history uses actual GTK success/error tags on the answer text."""

import json
import os
import subprocess

import pytest

if os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1':
    pytest.skip('Requires the isolated GTK runner', allow_module_level=True)

import gi
gi.require_version('Gtk', '3.0')

from recharge_ai_task import ping_delivery as pd
from recharge_ai_task.activity import ActivityLog, display_event
from recharge_ai_task.config import AppConfig
from recharge_ai_task.pings import PingConfig
from recharge_ai_task.status_log import StatusLog


@pytest.mark.parametrize('received', [True, False])
def test_ping_answer_or_missing_reply_uses_correct_text_tag(monkeypatch, received):
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    answer = 'ok <received>\nSecond line'
    output = json.dumps({'result': answer}) if received else ''
    result = pd.send_ping(PingConfig(id='colored', provider='claude', model='haiku'), AppConfig(), verify_quota=False,
                          runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 0, output, ''))
    log = StatusLog()
    try:
        for event in ActivityLog().read():
            text, level = display_event(event)
            log.write(text, level, timestamp=event['created'], attributed=True)
        content = log.text()
        needle = 'Reply text: ' + answer if received else 'No answer received'
        position = content.index(needle) + (len('Reply text: ') if received else 0)
        tags = {tag.props.name for tag in log.buffer.get_iter_at_offset(position).get_tags()}
        expected = 'success' if received else 'error'
        assert expected in tags
        assert ('error' if received else 'success') not in tags
        assert result.ok == received
    finally:
        log.destroy()


@pytest.mark.parametrize('confirmed', [True, False])
def test_ping_reset_confirmation_or_denial_uses_correct_text_tag(monkeypatch, confirmed):
    import time
    from recharge_ai_task.quota import Quota, RateWindow
    monkeypatch.setattr(pd, '_discover_executable', lambda *args: '/fake/claude')
    quota = Quota('test', RateWindow(1, 10080, int(time.time()) + 3600 if confirmed else 0), None, False)
    pd.send_ping(PingConfig(id='reset-color', provider='claude', model='haiku', mode='auto_weekly'), AppConfig(),
                 runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 0, '{"result":"ok"}', ''),
                 quota_fetcher=lambda *args: quota)
    log = StatusLog()
    try:
        for event in ActivityLog().read():
            text, level = display_event(event)
            log.write(text, level, timestamp=event['created'], attributed=True)
        content = log.text()
        needle = 'Reset timer confirmed' if confirmed else 'Reset not confirmed'
        tags = {tag.props.name for tag in log.buffer.get_iter_at_offset(content.index(needle)).get_tags()}
        assert ('success' if confirmed else 'error') in tags
        reply_tags = {tag.props.name for tag in log.buffer.get_iter_at_offset(content.index('Reply text: ok')).get_tags()}
        assert 'success' in reply_tags
    finally:
        log.destroy()
