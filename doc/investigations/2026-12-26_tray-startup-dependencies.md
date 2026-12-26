# Tray startup dependencies and accessibility warnings

## Confirmed failure

The failing Linux executable from 2026-12-25 raised `ImportError: cannot import name '_imaging' from 'PIL'` while importing `PIL.Image`. A diagnostic copy of that executable printed the original exception chain. The tray handler had replaced the exception with `Tray app requires: pip install 'recharge-ai-task[tray]'`, which incorrectly suggested that installing Python packages would repair a standalone executable.

The repository virtualenv contained Python 3.12 packages, but its `/usr/bin/python3` interpreter ran Python 3.14.4. Importing the old Pillow installation with that interpreter also failed to load `_imaging`. These observations confirm an interpreter/package mismatch in the local environment and a missing usable Pillow extension in the old executable. They do not establish which command produced the old artifact.

Rebuilding with matching Python 3.14 dependencies produced an executable that stayed running in a private Xvfb and D-Bus session with accessibility enabled. The Linux build now imports `PIL.Image` and creates an image before removing older launchers or building. This checks native Pillow support, as well as importing pystray through its display-independent dummy backend. The existing PyInstaller Pillow hook collects the matching native extension when the build environment is valid.

After a system Python upgrade, recreate the build virtualenv with that system interpreter and system site packages, then install `.[tray,dev]`. Do not copy native extension modules between Python versions. The tray now includes the original exception in startup errors and reserves the optional-dependency installation hint for missing source-install packages. A standalone executable must be rebuilt or replaced when its bundled Python dependencies fail.

## Accessibility warning

GTK's warning about permission denied on `/root/.cache/at-spi/bus_0` is separate from the confirmed Pillow failure. During this investigation, the current user session's `org.a11y.Bus.GetAddress` returned `/run/user/1000/at-spi/bus_0`. The private desktop session successfully activated the accessibility bus and registry. The original root-owned socket warning was not reproduced, and its source is unconfirmed.

Run the application as the logged-in desktop user. If the warning returns, inspect the inherited `AT_SPI_BUS_ADDRESS` and the address advertised by the desktop session's `org.a11y.Bus.GetAddress`. A root-owned address requires correction of the session or its stale environment; installing Pillow cannot repair it. Do not disable accessibility globally or loosen socket permissions: native Goal controls and accessible target delivery depend on AT-SPI.

## Regression coverage

- [Tray startup diagnostics](../../tests/test_tray_startup.py) cover missing source dependencies, GTK initialization errors, standalone dependency failures, and Wayland guidance.
- [Linux build preflight](../../tests/test_linux_build_preflight.py) reproduces a missing Pillow native extension and checks that the build stops before replacing existing executables.

## Verification correction and session impact

The later [Goal socket-loss investigation](2026-12-26_goal-accessibility-socket-loss.md) found that the raw packaged Xvfb/D-Bus checks described above inherited the login runtime directory. They verified the Pillow fix but did not safely isolate AT-SPI. The packaged regression now uses the enforced GUI runner and rejects an unsafe runtime before launching the executable. The shared socket was repaired with user authorization; live Goal recovery still requires the existing ChatGPT process to reconnect.
