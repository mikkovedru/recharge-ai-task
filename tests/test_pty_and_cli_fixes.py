"""Regression tests for POSIX PTY UTF-8/cleanup, Gemini detection, and CLI fixes."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import threading

import pytest

from recharge_ai_task import cli, providers, target_delivery
from recharge_ai_task.config import AppConfig
from recharge_ai_task.targets import Target


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY tests")
def test_unix_pty_preserves_split_utf8_and_closes_fd():
    from recharge_ai_task.pty_unix import UnixPtySession

    read_fd, write_fd = os.pipe()

    class DummyProc:
        returncode = 0

        def poll(self):
            return None

    session = UnixPtySession(read_fd, DummyProc())
    try:
        # 'õ' (2 bytes) + '▄' (3 bytes) split across two separate reads.
        payload = "õ▄".encode("utf-8")
        os.write(write_fd, payload[:3])
        first = session.read(64)
        os.write(write_fd, payload[3:])
        second = session.read(64)
        assert first + second == "õ▄"
        assert "\ufffd" not in first + second
    finally:
        os.close(write_fd)
        session.close()
        session.close()  # Idempotent close.
    with pytest.raises(OSError):
        os.fstat(read_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY tests")
def test_unix_pty_spawn_closes_fds_on_missing_executable():
    from recharge_ai_task.pty_unix import spawn_pty

    before = set(os.listdir("/proc/self/fd")) if Path("/proc/self/fd").is_dir() else None
    with pytest.raises(FileNotFoundError):
        spawn_pty(["/nonexistent-recharge-test-binary"], (24, 80))
    if before is not None:
        after = set(os.listdir("/proc/self/fd"))
        assert after <= before


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY tests")
def test_forward_stdin_preserves_multibyte_utf8(monkeypatch):
    from recharge_ai_task import pty_unix
    from recharge_ai_task.pty_backend import StopEvent

    read_fd, write_fd = os.pipe()
    written = []
    stop = StopEvent()

    class FakePty:
        def isalive(self):
            return not stop.is_set()

        def write(self, text):
            written.append(text)
            if "ä" in "".join(written):
                stop.set()

    class FakeStdin:
        def isatty(self):
            return True

        def fileno(self):
            return read_fd

    recorded_attrs = []
    monkeypatch.setattr(pty_unix.sys, "stdin", FakeStdin())
    monkeypatch.setattr(
        pty_unix.termios,
        "tcgetattr",
        lambda _fd: [
            pty_unix.termios.ICRNL | pty_unix.termios.IXON,
            0,
            0,
            pty_unix.termios.ICANON | pty_unix.termios.ECHO | pty_unix.termios.ISIG | pty_unix.termios.IEXTEN,
            0,
            0,
            [],
        ],
    )
    monkeypatch.setattr(pty_unix.termios, "tcsetattr", lambda _fd, _when, attr: recorded_attrs.append(list(attr)))

    thread = threading.Thread(target=pty_unix.forward_stdin, args=(FakePty(), stop))
    thread.start()
    try:
        os.write(write_fd, "tõ\r\x03ä".encode("utf-8"))
        thread.join(timeout=3)
    finally:
        stop.set()
        os.close(write_fd)
        os.close(read_fd)
        thread.join(timeout=2)
    assert "".join(written) == "tõ\r\x03ä"
    assert recorded_attrs and not (recorded_attrs[0][0] & (pty_unix.termios.ICRNL | pty_unix.termios.IXON))
    assert not (recorded_attrs[0][3] & (pty_unix.termios.ICANON | pty_unix.termios.ECHO | pty_unix.termios.ISIG | pty_unix.termios.IEXTEN))


def test_gemini_not_detected_when_only_antigravity_exists_under_dot_gemini(tmp_path, monkeypatch):
    from recharge_ai_task import claude, google_ai, muse, opencode, quota, session_catalog

    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (home / ".gemini" / "config").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    for var in ("ANTIGRAVITY_CLI_HOME", "ANTIGRAVITY_APP_HOME", "ANTIGRAVITY_CONFIG_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(providers, "codex_home", lambda: tmp_path / "codex")
    monkeypatch.setattr(claude, "claude_home", lambda: tmp_path / "claude")
    monkeypatch.setattr(session_catalog, "muse_home", lambda: tmp_path / "muse")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    def missing(*_):
        raise FileNotFoundError("missing")

    for module, attr in ((quota, "discover_codex"), (claude, "discover_claude"),
                         (muse, "discover_muse"), (opencode, "discover_opencode"),
                         (google_ai, "discover_google_cli")):
        monkeypatch.setattr(module, attr, missing)
    monkeypatch.setattr(providers, "discover_windows", lambda *_: [])

    detected = providers.installed_providers()
    assert "gemini" not in detected
    assert "antigravity" in detected

    (home / ".gemini" / "settings.json").write_text("{}", encoding="utf-8")
    assert "gemini" in providers.installed_providers()


def test_configure_supports_codex_path_and_rejects_conflicting_goal_flags(tmp_path):
    codex = tmp_path / "codex"
    codex.touch()
    assert cli.main(["configure", "--codex", str(codex), "--no-goal"]) == 0
    saved = AppConfig.load()
    assert saved.codex_path == str(codex)
    assert saved.goal_mode is False
    with pytest.raises(SystemExit) as exc:
        cli.main(["configure", "--goal", "--no-goal"])
    assert exc.value.code == 2


def test_send_thread_reports_actual_provider_name():
    target = Target("thread", "id-1", "Title", provider="antigravity")
    with pytest.raises(ValueError, match="Antigravity"):
        target_delivery._send_thread(target, "Continue")


@pytest.mark.parametrize("subcommand", ["run", "watch", "quota", "targets", "configure"])
def test_subcommand_help_does_not_create_config_dir(monkeypatch, subcommand):
    def forbidden():
        raise PermissionError("read-only config dir")
    monkeypatch.setattr(cli, "config_path", forbidden)
    monkeypatch.setattr(cli, "_load_user_config", forbidden)
    with pytest.raises(SystemExit) as exc:
        cli.main([subcommand, "--help"])
    assert exc.value.code == 0
