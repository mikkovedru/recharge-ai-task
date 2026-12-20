from pathlib import Path
import os
import subprocess
import sys

import pytest


def pytest_configure(config):
    if sys.platform.startswith('linux') and os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') == '1':
        from scripts.test_gui import require_isolated_session
        try:
            require_isolated_session(os.environ)
        except RuntimeError as exc:
            raise pytest.UsageError(str(exc)) from exc


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(tmp_path / "antigravity-cli"))
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(tmp_path / "antigravity"))
    monkeypatch.setenv("ANTIGRAVITY_CONFIG_HOME", str(tmp_path / "antigravity-config"))
    monkeypatch.setenv("ANTIGRAVITY_DESKTOP_CONFIG_DIR", str(tmp_path / "antigravity-desktop"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def windows_python_shebang_runner(monkeypatch):
    """Allow test fixture CLI scripts with Python shebangs to execute on Windows."""
    if sys.platform != "win32":
        return
    orig_popen = subprocess.Popen

    class _ShebangPopen(orig_popen):
        def __init__(self, args, *pargs, **kwargs):
            if not kwargs.get("shell") and isinstance(args, (list, tuple)) and args:
                first = Path(args[0])
                try:
                    if first.is_file():
                        with first.open("rb") as fh:
                            head = fh.readline(256)
                        if head.startswith(b"#!") and b"python" in head.lower():
                            args = [sys.executable, str(first), *args[1:]]
                except OSError:
                    pass
            super().__init__(args, *pargs, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _ShebangPopen)
