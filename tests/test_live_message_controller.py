"""Message drafts never become structural restarts or turn monitoring on."""
from dataclasses import replace
import time

import pytest

from recharge_ai_task.config import AppConfig
from recharge_ai_task import tray_control
from recharge_ai_task.targets import Target
from test_gui_control import wait_until


def test_custom_inherited_and_one_use_edits_keep_worker_and_cycle(monkeypatch):
    from recharge_ai_task import tray
    starts = []
    def run(config, stop):
        starts.append(config)
        stop.wait(10)
        return 0
    monkeypatch.setattr(tray, 'run_desktop_watch', run)
    target = Target('thread', 'chat', 'Chat', send_prompt=True, send_goal=False)
    AppConfig(desktop_targets=[target.to_dict()]).save()
    app = tray.TrayApp()
    try:
        app.control('start-watch')
        wait_until(lambda: len(starts) == 1)
        worker, state, stop = app._watch_thread, app._watch_state, app._watch_stop
        state.pending, state.wake_at = True, 12345
        state.delivered.add('previous recipient')
        state.completed_actions[target.key] = ['goal']
        for custom, token in [('Custom draft', ''), ('', ''), ('Custom once', 'token-a'), ('New once', 'token-b'), (None, '')]:
            config = AppConfig.load()
            config.continue_prompt = 'Current default'
            config.desktop_targets = [replace(target, custom_prompt=custom, custom_prompt_once=token).to_dict()]
            config.save()
            result = app.control('reload')
            assert not result['restarting']
            assert app._watch_thread is worker and not stop.is_set()
        time.sleep(.7)
        assert len(starts) == 1
        assert state.pending and state.wake_at == 12345
        assert state.delivered == {'previous recipient'} and state.completed_actions[target.key] == ['goal']
        # A limit is still structural; ignoring all recipient policies would
        # make this fail while masking the original text-edit problem.
        config = AppConfig.load()
        config.desktop_targets = [replace(target, prompt_limit=3).to_dict()]
        config.save()
        assert app.control('reload')['restarting']
        revision = app._restart_revision
        config = AppConfig.load(); config.continue_prompt = 'Edit during restart'; config.save()
        assert app.control('reload')['restarting']
        assert app._restart_revision == revision
        wait_until(lambda: len(starts) == 2 and not app.control('status')['restarting'])
        assert app._watch_state is state
        app.control('stop-watch')
        wait_until(lambda: not app.control('status')['desktop_watch'])
        config = AppConfig.load()
        config.desktop_targets = [replace(target, custom_prompt='Edited while off').to_dict()]
        config.save()
        assert not app.control('reload')['watch_requested']
        assert len(starts) == 2
    finally:
        app.stop_service()
        if app._watch_thread:
            app._watch_thread.join(2)


def test_shared_restart_projection_ignores_only_message_settings():
    target = Target('thread', 'chat', 'Chat', send_prompt=True, send_goal=False)
    config = AppConfig(desktop_targets=[target.to_dict()])
    before = tray_control.watch_restart_settings(tray_control.watch_settings(config))
    config.continue_prompt = 'Edited default'
    config.desktop_targets = [replace(target, custom_prompt='Edited custom', custom_prompt_once='new-token').to_dict()]
    assert tray_control.watch_restart_settings(tray_control.watch_settings(config)) == before
    config.desktop_targets = [replace(target, prompt_limit=2).to_dict()]
    assert tray_control.watch_restart_settings(tray_control.watch_settings(config)) != before


@pytest.mark.parametrize('custom,token', [(None, ''), ('', ''), ('', 'armed-token')])
def test_valid_message_resumes_a_saved_on_request_waiting_for_a_draft(monkeypatch, custom, token):
    from recharge_ai_task import tray
    starts = []
    def run(config, stop):
        starts.append(config)
        stop.wait(10)
        return 0
    monkeypatch.setattr(tray, 'run_desktop_watch', run)
    target = Target('thread', 'draft', 'Draft', send_prompt=True, send_goal=False,
        custom_prompt=custom, custom_prompt_once=token)
    AppConfig(monitoring_enabled=True, continue_prompt=' ' if custom is None else 'Default',
        desktop_targets=[target.to_dict()]).save()
    app = tray.TrayApp()
    try:
        app._restore_monitoring()
        wait_until(lambda: bool(app.control('status')['watch_pause_reason']))
        assert not starts and AppConfig.load().monitoring_enabled
        config = AppConfig.load()
        if custom is None:
            config.continue_prompt = 'Valid default'
        else:
            config.desktop_targets = [replace(target, custom_prompt='Valid custom').to_dict()]
        config.save()
        app.control('reload')
        wait_until(lambda: len(starts) == 1 and app.control('status')['desktop_watch'])
        assert not app.control('status')['watch_pause_reason']
    finally:
        app.stop_service()
        if app._watch_thread:
            app._watch_thread.join(2)
