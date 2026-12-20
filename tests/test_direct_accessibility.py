"""Direct native accessibility must remain scoped to the verified process."""
import os
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

if os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1':
    pytest.skip('Requires Linux native accessibility', allow_module_level=True)

from recharge_ai_task import direct_accessibility as api, desktop_goal_ui as ui


@pytest.fixture
def listeners(tmp_path, monkeypatch):
    process = tmp_path / 'proc' / '42'
    (process / 'fd').mkdir(parents=True)
    (process / 'net').mkdir()
    sockets, paths = [], []
    for i in range(2):
        directory = tmp_path / f'at-spi2-fixture{i}'
        directory.mkdir(mode=0o700)
        path = directory / 'socket'
        connection = socket.socket(socket.AF_UNIX)
        connection.bind(str(path))
        sockets.append(connection)
        paths.append(path)
    (process / 'fd/3').symlink_to('socket:[500]')
    (process / 'net/unix').write_text('Num RefCount Protocol Flags Type St Inode Path\n' + '\n'.join(
        f'0: 2 0 00010000 0001 01 {500+i} {path}' for i, path in enumerate(paths)))
    monkeypatch.setattr(api, 'PROC', tmp_path / 'proc')
    yield process, paths
    for connection in sockets:
        connection.close()


def test_direct_listener_discovery_uses_only_the_verified_process_descriptors(listeners):
    process, paths = listeners
    assert api.application_socket(42) == paths[0]


def test_direct_listener_discovery_rejects_ambiguous_owned_listeners(listeners):
    process, paths = listeners
    (process / 'fd/4').symlink_to('socket:[501]')
    with pytest.raises(api.AccessibilityUnavailable, match='found 2'):
        api.application_socket(42)


def test_direct_listener_discovery_rejects_nonprivate_or_missing_socket(listeners):
    process, paths = listeners
    paths[0].parent.chmod(0o755)
    with pytest.raises(api.AccessibilityUnavailable, match='found 0'):
        api.application_socket(42)
    paths[0].parent.chmod(0o700)
    paths[0].unlink()
    with pytest.raises(api.AccessibilityUnavailable, match='found 0'):
        api.application_socket(42)


def peer_connection(monkeypatch, *, pid=42, uid=None, owner=':1.fixture', root=api.ROOT, failure=None):
    calls, closed = [], []
    credentials = SimpleNamespace(get_unix_pid=lambda: pid, get_unix_user=lambda: os.getuid() if uid is None else uid)
    def call(*args):
        calls.append(args)
        if failure is not None:
            raise failure
        if args[3] == 'GetApplication':
            value = ((owner, root),)
        elif args[3] == 'GetChildren':
            value = ([(owner, '/child')],)
        else:
            value = (75,)
        return SimpleNamespace(unpack=lambda: value)
    connection = SimpleNamespace(call_sync=call, is_closed=lambda: bool(closed), close_sync=lambda _: closed.append(True),
        get_stream=lambda: SimpleNamespace(get_socket=lambda: SimpleNamespace(get_credentials=lambda: credentials)))
    monkeypatch.setattr(api, 'application_socket', lambda _: api.Path('/private/at-spi2-fixture/socket'))
    flags = []
    monkeypatch.setattr(api.Gio.DBusConnection, 'new_for_address_sync', lambda address, flag, *_: flags.append(flag) or connection)
    return calls, closed, flags


def test_direct_peer_preserves_reference_identity_without_a_bus_daemon(monkeypatch):
    calls, closed, flags = peer_connection(monkeypatch)
    bus = api.DirectApplicationBus(42)
    app = bus.application(42)
    child, = list(app)
    assert child.owner == ':1.fixture' and child.path == '/child'
    assert flags == [api.Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT]
    assert all(call[0] is None for call in calls)
    assert [call[3] for call in calls] == ['GetApplication', 'GetChildren']
    with pytest.raises(RuntimeError, match='left the verified'):
        api.Accessible(bus, ':1.other', '/other')
    with pytest.raises(RuntimeError, match='process changed'):
        bus.application(43)
    bus.close()
    assert closed == [True]


@pytest.mark.parametrize('pid,uid', [(99, None), (42, os.getuid()+1)])
def test_direct_peer_credentials_are_checked_before_any_accessibility_query(monkeypatch, pid, uid):
    calls, closed, flags = peer_connection(monkeypatch, pid=pid, uid=uid)
    with pytest.raises(RuntimeError, match='peer does not match'):
        api.DirectApplicationBus(42)
    assert calls == [] and closed == [True]


@pytest.mark.parametrize('owner,root', [('', api.ROOT), (':1.fixture', '/different')])
def test_direct_peer_rejects_invalid_application_references(monkeypatch, owner, root):
    calls, closed, flags = peer_connection(monkeypatch, owner=owner, root=root)
    with pytest.raises(RuntimeError, match='invalid application identity'):
        api.DirectApplicationBus(42)
    assert len(calls) == 1 and closed == [True]


@pytest.mark.parametrize('code,expected', [('TIMED_OUT', api.AccessibilityTimeout), ('CLOSED', api.AccessibilityUnavailable)])
def test_direct_peer_does_not_replay_a_failed_native_action(monkeypatch, code, expected):
    calls, closed, flags = peer_connection(monkeypatch)
    bus = api.DirectApplicationBus(42)
    error = api.GLib.Error.new_literal(api.Gio.io_error_quark(), 'fixture failure', getattr(api.Gio.IOErrorEnum, code))
    def fail(*args):
        calls.append(args)
        raise error
    bus.connection.call_sync = fail
    with pytest.raises(expected):
        bus.call(bus.owner, '/button', 'org.a11y.atspi.Action', 'DoAction', '(i)', (0,))
    assert [call[3] for call in calls] == ['GetApplication', 'DoAction']
    assert closed == ([] if code == 'TIMED_OUT' else [True])


def test_goal_preflight_recovers_missing_shared_bus_through_verified_peer(monkeypatch):
    calls = []
    def missing(**kwargs):
        raise ui.AccessibilityUnavailable('Advertised socket is missing; no Goal action sent')
    direct = SimpleNamespace(application=lambda pid: calls.append(pid) or 'verified app')
    monkeypatch.setattr(ui, '_application_bus', None)
    monkeypatch.setattr(ui, 'ApplicationBus', missing)
    monkeypatch.setattr(ui, 'DirectApplicationBus', lambda pid, **kwargs: direct)
    assert ui.preflight_accessibility(42) == 'verified app'
    assert calls == [42] and ui._application_bus is direct


def test_goal_preflight_does_not_switch_transport_after_a_timeout(monkeypatch):
    def slow(**kwargs):
        raise ui.AccessibilityTimeout('Slow shared bus')
    monkeypatch.setattr(ui, '_application_bus', None)
    monkeypatch.setattr(ui, 'ApplicationBus', slow)
    monkeypatch.setattr(ui, 'DirectApplicationBus', lambda *a, **k: pytest.fail('Replayed a timed-out request'))
    with pytest.raises(ui.AccessibilityTimeout):
        ui.preflight_accessibility(42)


def test_goal_preflight_recovers_an_unregistered_application_through_its_peer(monkeypatch):
    closed = []
    def unregistered(_):
        raise ui.AccessibilityUnavailable('Application is not registered')
    shared = SimpleNamespace(application=unregistered, close=lambda: closed.append(True))
    direct = SimpleNamespace(application=lambda pid: 'verified app')
    monkeypatch.setattr(ui, '_application_bus', shared)
    monkeypatch.setattr(ui, 'DirectApplicationBus', lambda pid, **kwargs: direct)
    assert ui.preflight_accessibility(42) == 'verified app'
    assert closed == [True] and ui._application_bus is direct


def test_direct_connection_handshake_has_a_cancellable_deadline(monkeypatch):
    monkeypatch.setattr(api, 'application_socket', lambda _: api.Path('/private/at-spi2-fixture/socket'))
    class Timer:
        def __init__(self, seconds, callback):
            assert seconds == .1
            self.callback = callback
        def start(self): self.callback()
        def cancel(self): pass
    monkeypatch.setattr(api.threading, 'Timer', Timer)
    def connect(address, flags, observer, cancellable):
        assert cancellable.is_cancelled()
        raise api.GLib.Error.new_literal(api.Gio.io_error_quark(), 'Cancelled', api.Gio.IOErrorEnum.CANCELLED)
    monkeypatch.setattr(api.Gio.DBusConnection, 'new_for_address_sync', connect)
    with pytest.raises(api.AccessibilityTimeout, match='after 0.1s'):
        api.DirectApplicationBus(42, timeout_ms=100)


def test_direct_peer_protocol_recovers_goal_preflight_with_a_real_native_fixture(tmp_path):
    source = r'''
import os,subprocess,sys,time
from contextlib import closing
from recharge_ai_task import desktop_goal_ui as ui
from recharge_ai_task.direct_accessibility import DirectApplicationBus
fixture = """
import gi
gi.require_version('Gtk','3.0')
from gi.repository import Gtk,GLib
w=Gtk.Window(title='Direct accessibility fixture')
b=Gtk.Button(label='Fixture action')
b.connect('clicked',lambda *_:b.set_label('Accepted'))
w.add(b);w.show_all()
GLib.timeout_add(200,lambda:print('ready',flush=True) or False)
Gtk.main()
"""
p=subprocess.Popen([sys.executable,'-c',fixture],stdout=subprocess.PIPE,text=True,env=dict(os.environ,GTK_MODULES='atk-bridge',GIO_USE_VFS='local'))
try:
    assert p.stdout.readline().strip()=='ready'
    # ATK creates its peer listener when a normal client requests the address.
    # Model a desktop whose listener existed before its shared socket vanished.
    with closing(ui.ApplicationBus()) as shared:
        app=shared.application(p.pid)
        address=app.call('org.a11y.atspi.Application','GetApplicationBusAddress')[0]
        assert address.startswith('unix:')
    def missing(**kwargs):raise ui.AccessibilityUnavailable('Synthetic missing shared socket')
    ui.ApplicationBus=missing
    app=ui.preflight_accessibility(p.pid)
    assert isinstance(ui._application_bus,DirectApplicationBus)
    frame,=list(app)
    assert frame.name=='Direct accessibility fixture'
    button,=list(frame)
    assert button.name=='Fixture action'
    assert button.queryAction().doAction(0)
    deadline=time.monotonic()+3
    while button.name!='Accepted':
        assert time.monotonic()<deadline
        time.sleep(.05)
    from gi.repository import Atspi
    assert not Atspi.is_initialized()
finally:
    if ui._application_bus:ui._application_bus.close()
    p.terminate();p.wait(timeout=5)
'''
    runtime = tmp_path / 'runtime'
    runtime.mkdir(mode=0o700)
    result = subprocess.run(['dbus-run-session', '--', sys.executable, '-c', source],
        env=dict(os.environ, XDG_RUNTIME_DIR=str(runtime), GDK_BACKEND='x11', WAYLAND_DISPLAY='private-direct-peer-test'),
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
