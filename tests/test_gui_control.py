"""Local control, startup truth, and failure recovery without sending signals."""
import os
import signal
import stat
import sys
import time

import pytest

from recharge_ai_task import autostart, config, quota, tray_control
from recharge_ai_task.config import AppConfig
from recharge_ai_task.targets import Target

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux tray control and startup integration")


def test_local_control_roundtrip_and_cleanup():
    calls = []
    def handler(command):
        calls.append(command)
        if command != "status":
            raise ValueError("unknown command")
        return {"desktop_watch": False}
    server = tray_control.ControlServer(handler)
    server.start()
    try:
        assert stat.S_IMODE(tray_control.control_path().stat().st_mode) == 0o600
        assert tray_control.request() == {"desktop_watch": False}
        with pytest.raises(RuntimeError, match="unknown command"):
            tray_control.request("wrong")
        with pytest.raises(RuntimeError, match="already running"):
            tray_control.ControlServer(handler).start()
        assert tray_control.request()["desktop_watch"] is False
    finally:
        server.close()
    assert not tray_control.control_path().exists()


def test_control_does_not_replace_unrelated_file():
    path = tray_control.control_path()
    path.write_text("keep me")
    with pytest.raises(RuntimeError, match="unrelated"):
        tray_control.ControlServer(lambda _: {}).start()
    assert path.read_text() == "keep me"


def test_atomic_save_preserves_old_settings_if_replace_fails(monkeypatch):
    AppConfig(continue_prompt="old").save()
    before = config.config_path().read_bytes()
    def fail(*_): raise OSError("disk error")
    monkeypatch.setattr(config.os, "replace", fail)
    with pytest.raises(OSError):
        AppConfig(continue_prompt="new").save()
    assert config.config_path().read_bytes() == before
    assert not list(config.config_dir().glob("*.tmp"))


def test_startup_entry_has_marker_and_respects_disabled_os_setting(tmp_path, monkeypatch):
    monkeypatch.setattr(autostart.sys, "platform", "linux")
    path = tmp_path / "tray.desktop"
    monkeypatch.setattr(autostart, "autostart_target", lambda: path)
    autostart.set_autostart(True)
    assert autostart.is_autostart_enabled()
    assert "--autostart" in path.read_text()
    path.write_text(path.read_text() + "Hidden=true\n")
    assert not autostart.is_autostart_enabled()
    autostart.set_autostart(True)
    path.write_text(path.read_text().replace("Autostart-enabled=true", "Autostart-enabled=false"))
    assert not autostart.is_autostart_enabled()
    autostart.set_autostart(False)
    assert not path.exists()


def test_quiet_quota_server_times_out_and_is_killed(tmp_path, monkeypatch):
    executable = tmp_path / "codex"
    pidfile = tmp_path / "pid"
    tmp_pidfile = tmp_path / "pid.tmp"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, time\n"
        f"with open({str(tmp_pidfile)!r}, 'w', encoding='utf-8') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "    f.flush()\n"
        "    os.fsync(f.fileno())\n"
        f"os.replace({str(tmp_pidfile)!r}, {str(pidfile)!r})\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    real_rpc = quota._rpc
    readiness = {}
    def wait_then_rpc(proc, pending, method, params=None, *, responses, timeout=quota.QUOTA_PROBE_TIMEOUTS.initialization):
        if method == "initialize":
            deadline = time.monotonic() + 5
            while not pidfile.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert pidfile.exists(), f"Quota server stub did not write pidfile before deadline (returncode={proc.poll()})"
            readiness["started"] = time.monotonic()
        return real_rpc(proc, pending, method, params, responses=responses, timeout=timeout)
    monkeypatch.setattr(quota, "_rpc", wait_then_rpc)
    try:
        with pytest.raises(TimeoutError, match="initialize"):
            quota.fetch_quota(str(executable), timeout=0.5)
        assert time.monotonic() - readiness["started"] < 5
        pid = int(pidfile.read_text(encoding="utf-8"))
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if pidfile.exists():
            pid = int(pidfile.read_text(encoding="utf-8"))
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_watch_controller_tracks_actual_thread_and_settings(monkeypatch):
    from recharge_ai_task import tray
    monkeypatch.setattr(tray, "discover_codex", lambda _: "codex")
    monkeypatch.setattr(tray, "is_autostart_enabled", lambda: False)
    def watch(_cfg, stop):
        _cfg.state.progress = {"phase": "waiting_quota", "next_check_at": 1234}
        stop.wait(5)
        return 0
    monkeypatch.setattr(tray, "run_desktop_watch", watch)
    AppConfig(desktop_targets=[Target("thread", "a", "A").to_dict()]).save()
    app = tray.TrayApp(launched_at_startup=True)
    server = tray_control.ControlServer(app.control)
    server.start()
    try:
        assert not tray_control.request()["desktop_watch"]
        status = tray_control.request("start-watch")
        assert status["desktop_watch"] and status["launched_at_startup"]
        assert status["watch_progress"] == {"phase": "waiting_quota", "next_check_at": 1234}
        assert status["watch_settings"]["targets"] == [[Target("thread", "a", "A").key, True, True]]
        changed = AppConfig.load()
        changed.continue_prompt = "New signal"
        changed.save()
        tray_control.request("reload")
        deadline = time.monotonic() + 3
        while tray_control.request()["watch_settings"]["signal"] != tray_control.prompt_digest("New signal"):
            assert time.monotonic() < deadline
            time.sleep(.02)
        assert tray_control.request()["auto_watch_restart"]
        tray_control.request("stop-watch")
        deadline = time.monotonic() + 2
        while tray_control.request()["desktop_watch"] and time.monotonic() < deadline:
            time.sleep(.02)
        assert not tray_control.request()["desktop_watch"]
        assert tray_control.request()["watch_progress"] is None
    finally:
        app.stop_service()
        server.close()


def test_watch_controller_rejects_empty_selection(monkeypatch):
    from recharge_ai_task import tray
    app = tray.TrayApp()
    with pytest.raises(RuntimeError, match="at least one target"):
        app.control("start-watch")
    assert not app.control("status")["desktop_watch"]


def test_automatic_watch_start_waits_for_block_and_manual_start_opts_in(monkeypatch):
    from recharge_ai_task import tray, watch, watch_state
    captured = []
    def runner(cfg, stop):
        captured.append(cfg.state.awaiting_initial_block)
        stop.wait(5)
        return 0
    monkeypatch.setattr(tray, "run_desktop_watch", runner)
    settings = AppConfig(desktop_targets=[Target("thread", "a", "A").to_dict()])
    settings.save()
    watch_state.save(watch_state.state_path(settings), watch.WatchState(
        pending=True, provider_states={'codex':watch_state.to_dict(watch.WatchState(pending=True))}))
    app = tray.TrayApp()
    try:
        assert app.control('status')['quota_blocked_start']
        app.control('start-watch-blocked')
        assert captured == [True]
        assert app._watch_state.provider_states['codex']['awaiting_initial_block']
        thread = app._watch_thread
        app.stop_service();thread.join(2)
        app.control('start-watch')
        assert captured == [True, False]
        assert not app._watch_state.provider_states['codex']['awaiting_initial_block']
    finally:
        thread = app._watch_thread
        app.stop_service()
        if thread:
            thread.join(2)


def test_simultaneous_gui_and_menu_start_create_one_watch(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from recharge_ai_task import tray
    calls = []
    def watch(_cfg, stop):
        calls.append(1)
        stop.wait(5)
        return 0
    monkeypatch.setattr(tray, "run_desktop_watch", watch)
    AppConfig(desktop_targets=[Target("thread", "a", "A").to_dict()]).save()
    app = tray.TrayApp()
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: app.start_desktop(), range(4)))
        assert calls == [1]
        assert app.control("status")["desktop_watch"]
    finally:
        thread = app._watch_thread
        app.stop_service()
        if thread:
            thread.join(2)


@pytest.mark.parametrize("args,command", [(["--targets"], "open-gui"), (["--settings"], "open-settings"), ([], "restore-tray")])
def test_tray_launch_reuses_existing_application(monkeypatch, args, command):
    from recharge_ai_task import tray
    calls = []
    monkeypatch.setattr(tray.sys, "argv", ["recharge-ai-task-tray", *args])
    monkeypatch.setattr(tray_control, "request", lambda action: calls.append(action) or {"pid": 123})
    monkeypatch.setattr(tray.TrayApp, "run", lambda *a, **kw: pytest.fail("Created a duplicate tray"))
    assert tray.main() == 0
    assert calls == [command]


@pytest.mark.parametrize("args,options", [(["--targets"], {"show_gui": True, "settings": False}),
                                        (["--settings"], {"show_gui": True, "settings": True})])
def test_first_gui_launch_runs_full_tray(monkeypatch, args, options):
    from recharge_ai_task import tray
    calls = []
    monkeypatch.setattr(tray.sys, "argv", ["recharge-ai-task-tray", *args])
    def missing(_): raise FileNotFoundError("no tray")
    monkeypatch.setattr(tray_control, "request", missing)
    monkeypatch.setattr(tray.TrayApp, "run", lambda self, **kw: calls.append(kw))
    assert tray.main() == 0
    assert calls == [options]


def test_gui_control_queues_the_right_window_action(monkeypatch):
    from recharge_ai_task import tray
    app, calls = tray.TrayApp(), []
    monkeypatch.setattr(app, "open_targets", lambda **kw: calls.append(kw))
    assert app.control("open-gui")["gui_control"]
    assert app.control("open-settings")["gui_control"]
    assert calls == [{"settings": False}, {"settings": True}]
    assert not app.control("status")["desktop_watch"]


def test_icon_default_toggles_but_open_menu_always_opens(monkeypatch):
    from recharge_ai_task import tray
    app, calls = tray.TrayApp(), []
    monkeypatch.setattr(app, "open_targets", lambda *a, **kw: calls.append(kw))
    menu = app._build_menu()
    menu(None)  # Icon activation invokes the hidden default action.
    assert calls == [{"toggle": True}]
    calls.clear()
    next(item for item in menu if item.text == "Open Recharge AI-task…")(None)
    assert calls == [{}]


def wait_until(check, timeout=3):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline
        time.sleep(.01)


def test_default_edits_keep_worker_and_structural_edits_retain_delivery_state(monkeypatch):
    from recharge_ai_task import tray
    calls, active = [], []
    monkeypatch.setattr(tray, "discover_codex", lambda _: "codex")
    def watch(cfg, stop):
        active.append(cfg)
        assert len(active) == 1, "Overlapping watch workers"
        calls.append(cfg)
        stop.wait(5)
        active.remove(cfg)
        return 0
    monkeypatch.setattr(tray, "run_desktop_watch", watch)
    AppConfig(desktop_targets=[Target("thread", "a", "A", send_prompt=True, send_goal=False).to_dict()]).save()
    app = tray.TrayApp()
    try:
        app.control("start-watch")
        wait_until(lambda:len(calls) == 1)
        calls[0].state.delivered.add("already sent")
        for text in ("Draft", "Second", "Final prompt"):
            config = AppConfig.load(); config.continue_prompt = text; config.save()
            assert not app.control("reload")["restarting"]
        time.sleep(.15)
        assert len(calls) == 1
        assert calls[0].settings_provider().continue_prompt == "Final prompt"
        assert "already sent" in calls[0].state.delivered
        config = AppConfig.load(); config.poll_seconds += 1; config.save()
        assert app.control("reload")["restarting"]
        wait_until(lambda:len(calls) == 2 and not app.control("status")["restarting"])
        assert calls[1].state is calls[0].state and "already sent" in calls[1].state.delivered
        app.control("stop-watch")
        wait_until(lambda:not app.control("status")["desktop_watch"])
        config = AppConfig.load(); config.poll_seconds += 1; config.save()
        app.control("reload")
        time.sleep(.7)
        assert len(calls) == 2 and not app.control("status")["watch_requested"]
    finally:
        app.stop_service()
        if app._watch_thread: app._watch_thread.join(2)


def test_stop_cancels_restart_while_previous_worker_is_finishing(monkeypatch):
    from recharge_ai_task import tray
    import threading
    finishing, release = threading.Event(), threading.Event()
    calls = []
    def watch(cfg, stop):
        calls.append(cfg)
        stop.wait(5)
        finishing.set()
        release.wait(3)
        return 0
    monkeypatch.setattr(tray, "run_desktop_watch", watch)
    monkeypatch.setattr(tray, "discover_codex", lambda _: "codex")
    AppConfig(desktop_targets=[Target("thread", "a", "A").to_dict()]).save()
    app = tray.TrayApp()
    try:
        app.control("start-watch")
        config = AppConfig.load(); config.poll_seconds += 1; config.save()
        app.control("reload")
        assert finishing.wait(2)
        assert app.control("status")["stopping"] and app.control("status")["restarting"]
        app.control("stop-watch")
        release.set()
        wait_until(lambda:not app.control("status")["desktop_watch"])
        time.sleep(.1)
        assert len(calls) == 1 and not app.control("status")["watch_requested"]
    finally:
        release.set(); app.stop_service()
        if app._watch_thread: app._watch_thread.join(2)


@pytest.mark.parametrize("empty_selection", [False, True])
def test_invalid_selection_pauses_but_default_drafts_keep_worker_running(monkeypatch, empty_selection):
    from recharge_ai_task import tray
    calls = []
    def watch(cfg, stop):
        calls.append(cfg)
        stop.wait(5)
        return 0
    monkeypatch.setattr(tray, "run_desktop_watch", watch)
    monkeypatch.setattr(tray, "discover_codex", lambda _: "codex")
    target = Target("thread", "a", "A", send_prompt=True, send_goal=False)
    AppConfig(desktop_targets=[target.to_dict()]).save()
    app = tray.TrayApp()
    try:
        app.control("start-watch")
        config = AppConfig.load()
        if empty_selection: config.desktop_targets = []
        else: config.continue_prompt = " "
        config.save(); app.control("reload")
        if not empty_selection:
            assert not app.control("status")["restarting"]
            assert app.control("status")["desktop_watch"]
            assert calls[0].settings_provider().continue_prompt == " "
            config.continue_prompt = "Valid"; config.save(); app.control("reload")
            assert len(calls) == 1 and calls[0].settings_provider().continue_prompt == "Valid"
            return
        wait_until(lambda:bool(app.control("status")["watch_pause_reason"]))
        status = app.control("status")
        assert status["watch_requested"] and not status["desktop_watch"] and not status["restarting"]
        assert next(item for item in app._build_menu() if item.text == tray.t("tray.stop")).enabled
        config.desktop_targets = [target.to_dict()]; config.continue_prompt = "Valid"; config.save()
        app.control("reload")
        wait_until(lambda:len(calls) == 2)
        assert app.control("status")["desktop_watch"] and not app.control("status")["watch_pause_reason"]
    finally:
        app.stop_service()
        if app._watch_thread: app._watch_thread.join(2)


def test_frozen_startup_command_explicitly_starts_only_the_tray(monkeypatch, tmp_path):
    executable = tmp_path / "recharge-ai-task"
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(executable))
    assert autostart._tray_command() == f'"{executable}" --tray --autostart'


@pytest.mark.parametrize("platform,suffix", [("linux", ""), ("win32", ".exe")])
def test_frozen_desktop_finds_cli_without_relaunching_itself(monkeypatch, tmp_path, platform, suffix):
    from recharge_ai_task import tray
    monkeypatch.setattr(tray.sys, "platform", platform)
    monkeypatch.setattr(tray.sys, "frozen", True, raising=False)
    desktop = tmp_path / ("recharge-ai-task" + suffix)
    desktop.touch()
    cli = tmp_path / ("recharge-ai-task-cli" + suffix)
    cli.touch()
    monkeypatch.setattr(tray.sys, "executable", str(desktop))
    assert tray._resolve_cli_exe() == [str(cli if platform == "win32" else desktop)]


def test_active_watch_accepts_custom_messages_with_empty_default(monkeypatch):
    from recharge_ai_task import tray
    monkeypatch.setattr(tray, 'discover_codex', lambda _: 'codex')
    monkeypatch.setattr(tray, 'is_autostart_enabled', lambda: False)
    calls=[]
    def run(config, stop):
        calls.append(config.continue_prompt)
        stop.wait(5)
        return 0
    monkeypatch.setattr(tray, 'run_desktop_watch', run)
    target=Target('thread','custom','Custom',send_prompt=True,send_goal=False,custom_prompt='Specific')
    AppConfig(desktop_targets=[target.to_dict()],continue_prompt='').save()
    app=tray.TrayApp()
    try:
        app.start_desktop()
        wait_until(lambda:bool(calls))
        config=AppConfig.load()
        config.prompt_limit=3
        config.save()
        app.control('status')
        wait_until(lambda:len(calls)==2)
        assert not app.control('status')['watch_pause_reason']
    finally:
        app.stop_service()


def test_manual_quota_check_wakes_the_worker_without_starting_another(monkeypatch):
    from recharge_ai_task import tray
    monkeypatch.setattr(tray,'discover_codex',lambda _:'codex')
    monkeypatch.setattr(tray,'is_autostart_enabled',lambda:False)
    checks=[]
    def run(config,stop):
        while not stop.is_set():
            checks.append(1)
            stop.wait(3600)
        return 0
    monkeypatch.setattr(tray,'run_desktop_watch',run)
    AppConfig(desktop_targets=[Target('thread','a','A',send_prompt=True,send_goal=False).to_dict()]).save()
    app=tray.TrayApp()
    try:
        with pytest.raises(RuntimeError,match='off'):app.control('check-quota')
        app.start_desktop()
        wait_until(lambda:len(checks)==1)
        worker=app._watch_thread
        assert app.control('check-quota')['manual_quota_check']
        wait_until(lambda:len(checks)==2)
        assert app._watch_thread is worker and worker.is_alive()
    finally:
        app.stop_service()


@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_monitoring_choice_survives_exit_and_normal_or_login_launch(monkeypatch, startup, enabled):
    from recharge_ai_task import tray
    monkeypatch.setattr(tray, "run_desktop_watch", lambda cfg, stop: stop.wait(5) and 0)
    target = Target("thread", "saved", "Saved", send_prompt=True, send_goal=False)
    AppConfig(desktop_targets=[target.to_dict()]).save()
    first = tray.TrayApp()
    first.control("start-watch")
    assert AppConfig.load().monitoring_enabled
    if not enabled:
        first.control("stop-watch")
    first.stop_service(preserve_monitoring=True)
    if first._watch_thread:
        first._watch_thread.join(2)
    assert AppConfig.load().monitoring_enabled is enabled
    second = tray.TrayApp(launched_at_startup=startup)
    try:
        second._restore_monitoring()
        if enabled:
            wait_until(lambda: second.control("status")["desktop_watch"])
            assert AppConfig.load().monitoring_enabled
        else:
            assert not second.control("status")["watch_requested"]
    finally:
        second.stop_service()
        if second._watch_thread:
            second._watch_thread.join(2)


def test_saved_on_choice_waits_for_valid_targets_and_can_be_stopped(monkeypatch):
    from recharge_ai_task import tray
    monkeypatch.setattr(tray, "run_desktop_watch", lambda cfg, stop: stop.wait(5) and 0)
    AppConfig(monitoring_enabled=True).save()
    app = tray.TrayApp()
    try:
        app._restore_monitoring()
        wait_until(lambda: bool(app.control("status")["watch_pause_reason"]))
        assert AppConfig.load().monitoring_enabled
        config = AppConfig.load()
        config.desktop_targets = [Target("thread", "later", "Later").to_dict()]
        config.save()
        app.control("reload")
        wait_until(lambda: app.control("status")["desktop_watch"])
        app.control("stop-watch")
        assert not AppConfig.load().monitoring_enabled
    finally:
        app.stop_service()
        if app._watch_thread:
            app._watch_thread.join(2)


@pytest.mark.parametrize('enabled', [False, True])
def test_startup_router_launch_does_not_enable_monitoring(monkeypatch, tmp_path, enabled):
    import threading
    from recharge_ai_task import tray, desktop_router
    target = Target('thread', 'saved', 'Saved', instance=str(tmp_path), send_prompt=True, send_goal=False)
    AppConfig(desktop_targets=[target.to_dict()], monitoring_enabled=False, launch_codex_desktop=enabled).save()
    called = threading.Event()
    monkeypatch.setattr(desktop_router, 'ensure_router', lambda t: called.set())
    app = tray.TrayApp()
    app._launch_saved_desktop()
    assert called.wait(.2) is enabled
    assert not app.control('status')['watch_requested']
    assert not AppConfig.load().monitoring_enabled


def test_fetch_quota_passes_codex_home_env_when_specified(tmp_path, monkeypatch):
    import json
    import subprocess

    profile_b = tmp_path / "profile-b"
    profile_b.mkdir()
    captured = {}

    class FakeStream:
        def __init__(self, lines):
            self._lines = iter(lines)

        def __iter__(self):
            return self._lines

        def close(self):
            return None

    class FakeProc:
        def __init__(self, args, **kwargs):
            captured["args"] = args
            captured["env"] = kwargs.get("env")
            self.stdin = self
            self.stdout = FakeStream([
                json.dumps({"id": 1, "result": {}}) + "\n",
                json.dumps({"id": 1, "result": {"rateLimits": {
                    "planType": "pro",
                    "primary": {"usedPercent": 15, "windowDurationMins": 300, "resetsAt": 12345},
                }}}) + "\n",
            ])

        def write(self, _text):
            return len(_text)

        def flush(self):
            return None

        def kill(self):
            return None

        def wait(self, timeout=None):
            return 0

        def close(self):
            return None

    monkeypatch.setattr(quota, "discover_codex", lambda _path=None: "/fake/codex")
    monkeypatch.setattr(subprocess, "Popen", FakeProc)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "profile-a"))

    result_b = quota.fetch_quota("/fake/codex", codex_home=profile_b)
    assert result_b.primary.used_percent == 15
    assert captured["args"] == ["/fake/codex", "app-server"]
    assert captured["env"] is not None
    assert captured["env"]["CODEX_HOME"] == str(profile_b)

    captured.clear()
    quota.fetch_quota("/fake/codex")
    assert captured["env"] is None


def test_watch_settings_compacts_large_prompts_for_ipc_status():
    import json

    cases = [
        (
            "single_70k",
            [Target("thread", "solo", "Solo", send_prompt=True, send_goal=False, custom_prompt="s" * 70_000)],
            "d" * 70_000,
        ),
        (
            "twenty_4k",
            [
                Target(
                    "thread",
                    f"t-{i:02d}",
                    f"Target {i:02d}",
                    send_prompt=True,
                    send_goal=False,
                    custom_prompt=f"p-{i:02d}-" + ("x" * (4_000 - len(f"p-{i:02d}-"))),
                    custom_prompt_once=f"tok-{i:02d}",
                )
                for i in range(20)
            ],
            "default-" + ("y" * 7_992),
        ),
    ]
    for _label, targets, default_prompt in cases:
        cfg = AppConfig(
            continue_prompt=default_prompt,
            desktop_targets=[t.to_dict() for t in targets],
            recipient_keys=[t.key for t in targets],
        )
        settings = tray_control.watch_settings(cfg)
        payload = {"status": {"desktop_watch": True, "watch_settings": settings}}
        encoded = json.dumps(payload).encode("utf-8") + b"\n"
        assert len(encoded) < tray_control.MAX_MESSAGE
        assert len(encoded) < 8192
        assert settings["signal"] != default_prompt
        for target, row in zip(sorted(targets, key=lambda t: t.key), settings["recipient_policies"]):
            assert row[0] == target.key
            assert row[1] != target.custom_prompt
            assert row[4] == target.custom_prompt_once

        server = tray_control.ControlServer(lambda _cmd: payload["status"])
        server.start()
        try:
            response = tray_control.request("status")
            assert response["watch_settings"] == settings
        finally:
            server.close()


def test_watch_settings_distinguishes_none_empty_whitespace_and_single_char_edits():
    base_prompt = "Continue working on the current task."
    edited_prompt = "Continue working on the current task!"
    base_target = Target("thread", "a", "A", send_prompt=True, send_goal=False)

    custom_variants = [None, "", " ", "  ", base_prompt, edited_prompt]
    custom_digests = []
    for custom in custom_variants:
        target = Target(
            base_target.kind,
            base_target.id,
            base_target.title,
            send_prompt=True,
            send_goal=False,
            custom_prompt=custom,
        )
        cfg = AppConfig(continue_prompt=base_prompt, desktop_targets=[target.to_dict()])
        settings = tray_control.watch_settings(cfg)
        assert settings == tray_control.watch_settings(cfg)
        digest = settings["recipient_policies"][0][1]
        custom_digests.append(digest)

    assert custom_digests[0] is None
    assert custom_digests[1] == ""
    assert len(set(custom_digests)) == len(custom_variants)

    signal_variants = ["", " ", "  ", base_prompt, edited_prompt]
    signal_digests = []
    for text in signal_variants:
        cfg = AppConfig(continue_prompt=text, desktop_targets=[base_target.to_dict()])
        signal_digests.append(tray_control.watch_settings(cfg)["signal"])

    assert signal_digests[0] == ""
    assert len(set(signal_digests)) == len(signal_variants)

    # Confirm 1-character change on a 70,000-character prompt changes watch_settings.
    long_a = "a" * 69_999 + "b"
    long_b = "a" * 69_999 + "c"
    cfg_a = AppConfig(continue_prompt=long_a, desktop_targets=[Target("thread", "a", "A", custom_prompt=long_a).to_dict()])
    cfg_b = AppConfig(continue_prompt=long_b, desktop_targets=[Target("thread", "a", "A", custom_prompt=long_b).to_dict()])
    cfg_c = AppConfig(continue_prompt=long_a, desktop_targets=[Target("thread", "a", "A", custom_prompt=long_b).to_dict()])
    settings_a = tray_control.watch_settings(cfg_a)
    settings_b = tray_control.watch_settings(cfg_b)
    settings_c = tray_control.watch_settings(cfg_c)
    assert settings_a != settings_b
    assert settings_a != settings_c
    assert settings_b != settings_c
    assert tray_control.watch_restart_settings(settings_a) == tray_control.watch_restart_settings(settings_b)
