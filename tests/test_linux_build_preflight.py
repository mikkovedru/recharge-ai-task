"""Reject incompatible Pillow installations before producing Linux releases."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux build script")
def test_linux_build_rejects_missing_pillow_native_extension(tmp_path):
    root = Path(__file__).resolve().parents[1]
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(root / "scripts/build_linux.sh", scripts / "build_linux.sh")
    dist = tmp_path / "dist"
    dist.mkdir()
    previous = dist / "recharge-ai-task"
    previous.write_text("previous working executable")
    legacy = dist / "recharge-ai-task-tray"
    legacy.write_text("previous tray executable")
    modules = tmp_path / "modules"
    modules.mkdir()
    (modules / "pystray.py").write_text("")
    pillow = modules / "PIL"
    pillow.mkdir()
    (pillow / "__init__.py").write_text("")
    (pillow / "Image.py").write_text("raise ImportError(\"cannot import name '_imaging' from 'PIL'\")\n")
    env = dict(os.environ, PYTHON=sys.executable, PYTHONPATH=str(modules))
    result = subprocess.run(["bash", str(scripts / "build_linux.sh")], env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert "_imaging" in result.stderr
    assert "Recreate the virtualenv with the current system Python" in result.stderr
    assert previous.read_text() == "previous working executable"
    assert legacy.read_text() == "previous tray executable"
    assert not (tmp_path / "build").exists()
