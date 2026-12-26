"""Opt-in packaged startup check; always use scripts/test_gui.py as the runner."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest

from scripts.test_gui import require_isolated_session


@pytest.mark.skipif(sys.platform != "linux" or not os.environ.get("RECHARGE_AI_TASK_FROZEN_EXECUTABLE"),
                    reason="Requires an explicitly selected Linux executable")
def test_frozen_tray_starts_and_answers_controller(tmp_path):
    # Validate before launching the executable: private D-Bus/Xvfb alone can
    # still unlink the login desktop's AT-SPI socket through XDG_RUNTIME_DIR.
    require_isolated_session(os.environ)
    binary = Path(os.environ["RECHARGE_AI_TASK_FROZEN_EXECUTABLE"]).resolve(strict=True)
    config = tmp_path / "frozen-config"
    env = dict(os.environ, RECHARGE_AI_TASK_CONFIG_DIR=str(config))
    for key in ("PYSTRAY_BACKEND", "AT_SPI_BUS_ADDRESS", "NO_AT_BRIDGE"):
        env.pop(key, None)
    output_path = tmp_path / "frozen-startup.log"
    with output_path.open("w+") as output:
        process = subprocess.Popen([str(binary), "--tray"], env=env, stdout=output, stderr=output)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                assert process.poll() is None, output_path.read_text()
                endpoint = config / "tray-control.sock"
                log = config / "tray.log"
                if endpoint.exists() and log.exists() and "tray started" in log.read_text():
                    break
                time.sleep(.1)
            else:
                pytest.fail("Packaged tray did not start its backend and controller: " + output_path.read_text())
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(3)
                connection.connect(str(endpoint))
                connection.sendall(b'{"command":"status"}\n')
                with connection.makefile("rb") as stream:
                    response = json.loads(stream.readline())
            assert "error" not in response, response
            assert isinstance(response["status"], dict)
            assert process.poll() is None, output_path.read_text()
            errors = output_path.read_text()
            assert "Tray startup failed" not in errors, errors
            assert "Tray app requires" not in errors, errors
            assert "Permission denied" not in errors, errors
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
