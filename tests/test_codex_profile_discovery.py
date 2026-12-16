"""Codex profiles of running processes are found after an in-place update."""
import os
import sys

import pytest

from recharge_ai_task.targets import discover_homes

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc layout")


def _process(root, pid, executable, home):
    folder = root / str(pid)
    folder.mkdir(parents=True)
    os.symlink(executable, folder / "exe")
    (folder / "environ").write_bytes(b"PATH=/usr/bin\0CODEX_HOME=" + os.fsencode(str(home)) + b"\0")


def test_running_codex_replaced_on_disk_keeps_its_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "default"))
    proc = tmp_path / "proc"
    _process(proc, 101, "/usr/bin/codex (deleted)", tmp_path / "updated-profile")
    _process(proc, 102, "/usr/bin/bash", tmp_path / "unrelated")
    homes = discover_homes(proc)
    assert (tmp_path / "updated-profile").resolve() in homes
    assert (tmp_path / "unrelated").resolve() not in homes
