"""Reject unsafe GTK launches and keep their runtime outside the login session."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from scripts import test_gui as runner

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux GUI runtime isolation')


def isolated_env(tmp_path):
    runtime = tmp_path / 'runtime'
    runtime.mkdir(mode=0o700)
    marker = runtime / runner.MARKER
    marker.write_text(json.dumps(dict(token='fixture', parent_runtime='/run/user/1000', parent_bus='unix:path=/old', parent_display=':0')))
    marker.chmod(0o600)
    return dict(XDG_RUNTIME_DIR=str(runtime), GDK_BACKEND='x11', DBUS_SESSION_BUS_ADDRESS='unix:path=/private',
                DISPLAY=':101', **{runner.TOKEN: 'fixture'})


def test_gui_session_requires_private_runtime_bus_and_display(tmp_path):
    env = isolated_env(tmp_path)
    runner.require_isolated_session(env)


@pytest.mark.parametrize('problem', ['missing-marker', 'public-runtime', 'public-marker', 'wrong-token', 'same-runtime', 'same-bus', 'same-display', 'wayland'])
def test_gui_session_rejects_unsafe_launch_before_gui_collection(tmp_path, problem):
    env = isolated_env(tmp_path)
    runtime = Path(env['XDG_RUNTIME_DIR'])
    if problem == 'missing-marker':
        (runtime / runner.MARKER).unlink()
    elif problem == 'public-runtime':
        runtime.chmod(0o755)
    elif problem == 'public-marker':
        (runtime / runner.MARKER).chmod(0o644)
    elif problem == 'wrong-token':
        env[runner.TOKEN] = 'other'
    elif problem == 'same-runtime':
        marker = runtime / runner.MARKER
        value = json.loads(marker.read_text())
        value['parent_runtime'] = str(runtime)
        marker.write_text(json.dumps(value))
    elif problem == 'same-bus':
        env['DBUS_SESSION_BUS_ADDRESS'] = 'unix:path=/old'
    elif problem == 'same-display':
        env['DISPLAY'] = ':0'
    elif problem == 'wayland':
        env['GDK_BACKEND'] = 'wayland'
    with pytest.raises(RuntimeError, match='Unsafe GUI test session.*scripts/test_gui.py'):
        runner.require_isolated_session(env)


def test_raw_gui_pytest_launch_fails_before_importing_gtk(tmp_path):
    env = dict(os.environ, RECHARGE_AI_TASK_GUI_TESTS='1', XDG_RUNTIME_DIR=str(tmp_path))
    env.pop(runner.TOKEN, None)
    result = subprocess.run([sys.executable, '-m', 'pytest', '--collect-only', '-q', 'tests/test_desktop_goal_ui.py'],
        cwd=runner.ROOT, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 4
    assert 'Unsafe GUI test session' in result.stderr and 'scripts/test_gui.py' in result.stderr
    assert 'dbind-WARNING' not in result.stderr and 'Couldn\'t connect to accessibility bus' not in result.stderr


def test_gui_runner_creates_private_namespace_and_preserves_parent_environment(tmp_path, monkeypatch):
    parent = dict(os.environ)
    monkeypatch.setattr(runner.shutil, 'which', lambda name: '/usr/bin/' + name)
    captured = {}
    def run(command, **kwargs):
        env = kwargs['env']
        runtime = Path(env['XDG_RUNTIME_DIR'])
        captured.update(runtime=runtime, command=command)
        assert runtime != Path(parent.get('XDG_RUNTIME_DIR', '/run/user/1000'))
        assert runtime.stat().st_mode & 0o777 == 0o700
        assert json.loads((runtime / runner.MARKER).read_text())['token'] == env[runner.TOKEN]
        assert env['RECHARGE_AI_TASK_GUI_TESTS'] == '1'
        assert env['RECHARGE_AI_TASK_CONFIG_DIR'] == str(runtime / 'recharge-config')
        assert 'AT_SPI_BUS_ADDRESS' not in env and 'WAYLAND_DISPLAY' not in env
        assert command[:4] == ['dbus-run-session', '--', 'xvfb-run', '-a']
        assert command[-2:] == ['--inside-session', 'tests/test_direct_accessibility.py']
        return SimpleNamespace(returncode=7)
    monkeypatch.setattr(runner.subprocess, 'run', run)
    assert runner.main(['tests/test_direct_accessibility.py']) == 7
    assert not captured['runtime'].exists()
    assert dict(os.environ) == parent


def test_gui_virtual_display_leaves_room_for_native_window_decorations(monkeypatch):
    monkeypatch.setattr(runner.shutil, 'which', lambda name: '/usr/bin/' + name)
    def run(command, **kwargs):
        screen = command[command.index('-s') + 1].split()[-1]
        width, height, depth = map(int, screen.split('x'))
        assert width > 1920 and height > 1080 and depth == 24
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess, 'run', run)
    assert runner.main([]) == 0


def test_inside_session_refuses_to_launch_window_manager_on_live_display(monkeypatch):
    monkeypatch.delenv(runner.TOKEN, raising=False)
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *a, **k: pytest.fail('Started a window manager before isolation validation'))
    with pytest.raises(RuntimeError, match='Unsafe GUI test session'):
        runner.main(['--inside-session'])



def test_gui_runner_keeps_native_service_configuration_outside_login_session(tmp_path, monkeypatch):
    keys = ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME')
    for key in keys:
        monkeypatch.setenv(key, str(tmp_path / ('login-' + key)))
    monkeypatch.setenv('GNOME_KEYRING_CONTROL', '/login/keyring')
    monkeypatch.setattr(runner.shutil, 'which', lambda name: '/usr/bin/' + name)
    def run(command, **kwargs):
        env = kwargs['env']
        runtime = Path(env['XDG_RUNTIME_DIR'])
        for key in keys:
            assert Path(env[key]).parent == runtime
            assert env[key] != os.environ[key]
        assert 'GNOME_KEYRING_CONTROL' not in env
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess, 'run', run)
    assert runner.main(['--collect-only']) == 0
    assert os.environ['GNOME_KEYRING_CONTROL'] == '/login/keyring'


def test_packaged_tray_check_rejects_raw_launch_before_starting_executable(tmp_path):
    executable = tmp_path / 'fixture-executable'
    started = tmp_path / 'executable-started'
    executable.write_text(f'#!{sys.executable}\nfrom pathlib import Path\nPath({str(started)!r}).touch()\n')
    executable.chmod(0o700)
    env = dict(os.environ, RECHARGE_AI_TASK_FROZEN_EXECUTABLE=str(executable),
               RECHARGE_AI_TASK_GUI_TESTS='0', XDG_RUNTIME_DIR=str(tmp_path))
    env.pop(runner.TOKEN, None)
    result = subprocess.run([sys.executable, '-m', 'pytest', '-q', 'tests/test_frozen_tray_startup.py'],
                            cwd=runner.ROOT, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'Unsafe GUI test session' in result.stdout
    assert not started.exists(), 'Packaged executable started before runtime isolation was checked'
