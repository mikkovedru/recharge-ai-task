"""Reach only a verified application's AT-SPI peer when its shared bus is down."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import threading
from urllib.parse import quote

from .scoped_accessibility import (
    ACCESSIBLE, ROOT, Accessible, ApplicationBus, AccessibilityTimeout,
    AccessibilityUnavailable, Gio, GLib,
)

PROC = Path('/proc')


def application_socket(pid):
    """Find an ATK peer listener held by this PID, never probe other apps."""
    process = PROC / str(pid)
    try:
        if process.stat().st_uid != os.getuid():
            raise RuntimeError('Direct accessibility requires a same-user application; no Goal action sent')
        inodes = set()
        for descriptor in (process / 'fd').iterdir():
            try:
                value = os.readlink(descriptor)
            except FileNotFoundError:
                continue  # The application closed a descriptor during discovery.
            if value.startswith('socket:[') and value.endswith(']'):
                inodes.add(value[8:-1])
        matches = set()
        for line in (process / 'net/unix').read_text().splitlines()[1:]:
            fields = line.split(maxsplit=7)
            if (len(fields) != 8 or fields[6] not in inodes or fields[3:6] != ['00010000', '0001', '01']):
                continue
            path = Path(fields[7])
            if not path.is_absolute() or path.name != 'socket' or not path.parent.name.startswith('at-spi2-'):
                continue
            try:
                parent, endpoint = path.parent.lstat(), path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid() and not parent.st_mode & 0o077
                    and stat.S_ISSOCK(endpoint.st_mode) and endpoint.st_uid == os.getuid()):
                matches.add(path)
    except OSError as exc:
        raise AccessibilityUnavailable(f'Could not inspect the verified application\'s direct accessibility listener: {exc}') from exc
    if len(matches) != 1:
        raise AccessibilityUnavailable(f'Expected one direct accessibility listener for PID {pid}; found {len(matches)}')
    return matches.pop()


class DirectApplicationBus(ApplicationBus):
    """Use AT-SPI's native peer protocol with kernel-verified process identity."""

    def __init__(self, pid, *, timeout_ms=1500):
        self.timeout_ms = timeout_ms
        self.direct_pid, self.owner, self.root = pid, None, ROOT
        self.connection = None
        self.address = 'unix:path=' + quote(str(application_socket(pid)), safe='/')
        cancellable = Gio.Cancellable.new()
        timer = threading.Timer(timeout_ms / 1000, cancellable.cancel)
        timer.daemon = True
        timer.start()
        try:
            # A peer connection does not send Hello to a bus daemon. Object
            # references still retain the application's original bus name.
            self.connection = Gio.DBusConnection.new_for_address_sync(
                self.address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT, None, cancellable)
        except GLib.Error as exc:
            if cancellable.is_cancelled():
                raise AccessibilityTimeout(f'Direct accessibility connection timed out after {timeout_ms / 1000:g}s; no Goal action sent') from exc
            raise AccessibilityUnavailable(f'Direct accessibility connection failed: {exc}') from exc
        finally:
            timer.cancel()
        try:
            self._verify_peer()
            owner, root = self.call(None, ROOT, ACCESSIBLE, 'GetApplication')[0]
            if not isinstance(owner, str) or not owner.startswith(':') or root != ROOT:
                raise RuntimeError('Direct accessibility returned an invalid application identity; no Goal action sent')
            self.owner = owner
        except Exception:
            self.close()
            raise

    def _verify_peer(self):
        try:
            credentials = self.connection.get_stream().get_socket().get_credentials()
        except GLib.Error as exc:
            raise AccessibilityUnavailable(f'Direct accessibility peer is unavailable: {exc}') from exc
        if credentials.get_unix_pid() != self.direct_pid or credentials.get_unix_user() != os.getuid():
            raise RuntimeError('Direct accessibility peer does not match the verified application; no Goal action sent')

    def application(self, pid):
        if pid != self.direct_pid:
            raise RuntimeError('The verified direct accessibility process changed; no Goal action sent')
        self._verify_peer()
        return Accessible(self, self.owner, self.root)

    def call(self, destination, path, interface, method, signature=None, args=()):
        if destination != self.owner:
            raise RuntimeError('Accessibility reference left the verified application')
        return super().call(None, path, interface, method, signature, args)
