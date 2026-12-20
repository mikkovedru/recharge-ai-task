#!/usr/bin/env python3
"""Run Linux GTK checks without sharing the login session's AT-SPI namespace."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
MARKER = '.recharge-gui-session.json'
TOKEN = 'RECHARGE_AI_TASK_GUI_SESSION'
GUIDANCE = 'Run .venv/bin/python scripts/test_gui.py [pytest arguments] for an isolated GTK/X11 session.'


def require_isolated_session(env):
    """Reject unsafe opt-in test launches before GTK modules are collected."""
    try:
        runtime = Path(env['XDG_RUNTIME_DIR'])
        info = runtime.lstat()
        marker = runtime / MARKER
        marker_info = marker.lstat()
        if (not runtime.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or not stat.S_ISREG(marker_info.st_mode)
                or marker_info.st_uid != os.getuid() or marker_info.st_mode & 0o077 or marker_info.st_size > 4096):
            raise ValueError('The test runtime and marker must be private and owned by this user')
        session = json.loads(marker.read_text())
        if not env.get(TOKEN) or session['token'] != env[TOKEN]:
            raise ValueError('The test session marker does not match')
        parent = session.get('parent_runtime')
        if (runtime.resolve() == Path(f'/run/user/{os.getuid()}')
                or parent and runtime.resolve() == Path(parent).resolve()):
            raise ValueError('GTK tests cannot use the login runtime directory')
        if (not env.get('DBUS_SESSION_BUS_ADDRESS') or env['DBUS_SESSION_BUS_ADDRESS'] == session.get('parent_bus')
                or not env.get('DISPLAY') or env['DISPLAY'] == session.get('parent_display')
                or env.get('GDK_BACKEND') != 'x11'):
            raise ValueError('GTK tests need a separate D-Bus session and X display')
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise RuntimeError(f'Unsafe GUI test session: {exc}. {GUIDANCE}') from exc


def run_session(arguments):
    require_isolated_session(os.environ)
    if shutil.which('openbox'):
        command = ['openbox']
    elif shutil.which('metacity'):
        command = ['metacity', '--sm-disable', '--no-composite']
    else:
        raise RuntimeError('GTK tests need openbox or metacity')
    from Xlib import display
    runtime = Path(os.environ['XDG_RUNTIME_DIR'])
    with (runtime / 'window-manager.log').open('w') as log:
        manager = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        try:
            with closing(display.Display()) as connection:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if manager.poll() is not None:
                        raise RuntimeError('The fixture window manager exited before startup')
                    if connection.screen().root.get_full_property(connection.intern_atom('_NET_SUPPORTING_WM_CHECK'), 0):
                        break
                    time.sleep(.05)
                else:
                    raise RuntimeError('The fixture window manager did not start within 10 seconds')
            return subprocess.run([sys.executable, '-m', 'pytest', *(arguments or ['-q'])], cwd=ROOT).returncode
        finally:
            manager.terminate()
            try:
                manager.wait(timeout=5)
            except subprocess.TimeoutExpired:
                manager.kill()
                manager.wait(timeout=5)


def main(arguments=None):
    arguments = list(sys.argv[1:] if arguments is None else arguments)
    if not sys.platform.startswith('linux'):
        raise RuntimeError('The GTK/X11 test runner requires Linux')
    if arguments[:1] == ['--inside-session']:
        return run_session(arguments[1:])
    for tool in ('dbus-run-session', 'xvfb-run'):
        if not shutil.which(tool):
            raise RuntimeError(f'GTK tests require {tool}')
    with tempfile.TemporaryDirectory(prefix='recharge-gui-') as directory:
        runtime = Path(directory)
        runtime.chmod(0o700)
        token = uuid.uuid4().hex
        marker = runtime / MARKER
        marker.write_text(json.dumps(dict(token=token, parent_runtime=os.environ.get('XDG_RUNTIME_DIR'),
            parent_bus=os.environ.get('DBUS_SESSION_BUS_ADDRESS'), parent_display=os.environ.get('DISPLAY'))))
        marker.chmod(0o600)
        env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), RECHARGE_AI_TASK_GUI_TESTS='1',
            XDG_CONFIG_HOME=str(runtime / 'config'), XDG_CACHE_HOME=str(runtime / 'cache'),
            XDG_DATA_HOME=str(runtime / 'data'),
            GDK_BACKEND='x11', XDG_SESSION_TYPE='x11', GIO_USE_VFS='local', GSETTINGS_BACKEND='memory',
            RECHARGE_AI_TASK_CONFIG_DIR=str(runtime / 'recharge-config'))
        env[TOKEN] = token
        for key in ('AT_SPI_BUS_ADDRESS', 'WAYLAND_DISPLAY', 'NO_AT_BRIDGE', 'DBUS_STARTER_ADDRESS', 'DBUS_STARTER_BUS_TYPE', 'GNOME_KEYRING_CONTROL'):
            env.pop(key, None)
        command = ['dbus-run-session', '--', 'xvfb-run', '-a', '-s', '-screen 0 1920x1200x24',
            sys.executable, str(Path(__file__).resolve()), '--inside-session', *arguments]
        return subprocess.run(command, cwd=ROOT, env=env).returncode


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
