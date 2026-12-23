"""POSIX PTY backend for Linux/macOS."""

from __future__ import annotations

import codecs
import errno
import fcntl
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time

from .pty_backend import StopEvent


class UnixPtySession:
    def __init__(self, master_fd: int, proc: subprocess.Popen[bytes]) -> None:
        self._master_fd = master_fd
        self._proc = proc
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._closed = False

    def read(self, size: int) -> str:
        if self._closed:
            return ""
        try:
            ready, _, _ = select.select([self._master_fd], [], [], 0.1)
            if not ready:
                return ""
            data = os.read(self._master_fd, size)
            if not data:
                return self._decoder.decode(b"", final=True)
            return self._decoder.decode(data)
        except OSError as exc:
            if exc.errno in {errno.EIO, errno.EBADF}:
                return self._decoder.decode(b"", final=True)
            raise

    def write(self, data: str) -> None:
        if self._closed:
            return
        os.write(self._master_fd, data.encode("utf-8"))

    def resize(self, rows: int, cols: int) -> None:
        if self._closed:
            return
        try:
            _set_winsize(self._master_fd, rows, cols)
        except OSError:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            os.close(self._master_fd)
        except OSError:
            pass

    def isalive(self) -> bool:
        return self._proc.poll() is None

    @property
    def exitstatus(self) -> int | None:
        return self._proc.returncode


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


def install_resize_handler(session: UnixPtySession):
    """Forward terminal resizes to the child PTY when running on the main thread."""
    if not hasattr(signal, "SIGWINCH") or threading.current_thread() is not threading.main_thread():
        return lambda: None

    def _on_resize(_signum, _frame):
        # shutil's fallback is (columns, lines).
        size = shutil.get_terminal_size(fallback=(120, 24))
        session.resize(size.lines, size.columns)

    previous = signal.getsignal(signal.SIGWINCH)
    signal.signal(signal.SIGWINCH, _on_resize)
    return lambda: signal.signal(signal.SIGWINCH, previous)


def _attach_controlling_tty() -> None:
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass


def spawn_pty(argv: list[str], dimensions: tuple[int, int]) -> UnixPtySession:
    rows, cols = dimensions
    master_fd, slave_fd = pty.openpty()
    try:
        _set_winsize(slave_fd, rows, cols)
        _set_winsize(master_fd, rows, cols)
        proc = subprocess.Popen(
            argv,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
            preexec_fn=_attach_controlling_tty,
        )
    except Exception:
        for fd in (slave_fd, master_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    os.close(slave_fd)
    return UnixPtySession(master_fd, proc)


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except Exception:
        return False


def forward_stdin(pty: UnixPtySession, stop: StopEvent) -> None:
    if not _stdin_is_tty():
        return
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        tty = termios.tcgetattr(fd)
        # Preserve CR (\r) and control keys (Ctrl+C, Ctrl+S/Q, Ctrl+V) so
        # raw-mode TUIs such as agy receive Enter and cancel keys unmodified.
        tty[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR | termios.IXON | termios.BRKINT | termios.INPCK | termios.ISTRIP)
        tty[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
        termios.tcsetattr(fd, termios.TCSANOW, tty)
        while not stop.is_set() and pty.isalive():
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                continue
            data = os.read(fd, 1024)
            if not data:
                break
            text = decoder.decode(data)
            if text:
                pty.write(text)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def sleep_with_proxy(
    pty: UnixPtySession,
    stop: StopEvent,
    wake_at: int,
    user_input: threading.Event | None = None,
) -> bool:
    while not stop.is_set() and pty.isalive():
        if user_input is not None and user_input.is_set():
            return False
        remaining = wake_at - int(time.time())
        if remaining <= 0:
            return True
        data = pty.read(4096)
        if data:
            sys.stdout.write(data)
            sys.stdout.flush()
        if user_input is not None and user_input.is_set():
            return False
        stop.wait(min(1.0, float(remaining)))
    return pty.isalive() and not stop.is_set()
