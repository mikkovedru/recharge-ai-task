# Goal delivery after accessibility socket loss

## Observed failure

The 2026-12-26 02:16 Goal attempt failed before activation. The advertised `/run/user/1000/at-spi/bus_0` socket was absent, and the verified ChatGPT process, PID 3462209, had no existing direct AT-SPI listener. A read-only process check confirmed that the original accessibility broker still held its listener while the filesystem endpoint was missing. The direct fallback therefore could not recover native controls. No Goal action was sent during investigation.

## Unsafe executable verification

The earlier tray dependency investigation used raw `dbus-run-session` and `xvfb-run` commands without a private `XDG_RUNTIME_DIR`. Those checks violated the existing [accessibility test isolation requirement](2026-11-07_missing-accessibility-bus.md#test-isolation). AT-SPI derives its socket namespace from the runtime directory and display, so a private D-Bus connection and X server alone do not isolate it.

The live AT-SPI directory's modification time was 02:10:48, during the final packaged startup check. This supports a link to those checks. There was no recorded filesystem socket identity before the first unsafe check, so the exact unlinking process and the original onset cannot be proven from the retained evidence. The checks were unsafe regardless of that uncertainty.

[The packaged tray regression](../../tests/test_frozen_tray_startup.py) now verifies isolation before launching an executable. It uses the existing enforced [GUI runner](../../scripts/test_gui.py), which creates private runtime, configuration, cache and data directories before starting D-Bus, Xvfb or GTK. A regression in [the runner tests](../../tests/test_gui_test_session.py) invokes the packaged check without a valid marker and confirms that the executable never starts. See [the contributor command](../../CONTRIBUTING.md#native-desktop-tests). Never use a raw D-Bus/Xvfb wrapper for packaged checks.

## Authorized service repair

The user authorized restarting only the accessibility service. The session bus identified its owner as PID 1749; its UID and `/usr/libexec/at-spi-bus-launcher` executable were verified before termination. The systemd user unit was inactive, so restarting that unit alone would not have restarted this D-Bus-activated owner. Only the verified launcher received SIGTERM. D-Bus then activated its replacement.

The new advertised socket existed and accepted a private D-Bus connection with a new bus GUID. Registry discovery, limited to references and their owner PIDs, found zero registrations for the existing ChatGPT process. Codex and running chats were not restarted. No native Goal action, composer input, saved target edit, or global accessibility preference change was made.

## Remaining recovery limit

The shared transport is repaired, but the running ChatGPT process must reconnect before native Goal sending can succeed. No supported way to force that reconnection in the existing process was verified. Fully quitting and reopening ChatGPT after running work is safe remains the manual recovery step. Closing its window alone may leave the process running. The existing diagnostic suggests a next launch with `--force-renderer-accessibility=complete` if native controls remain unavailable.

Do not treat a recreated socket, a tray controller response, or passing synthetic tests as proof of live Goal delivery. The earlier [direct connection investigation](2026-12-20_direct-goal-accessibility.md) still applies when an application already has a verified private listener; this process had none.

## Isolation validation

The packaged regression passed through the enforced GUI runner. A read-only check before and after the full runner confirmed that the repaired login bus advertised the same address and retained the same filesystem socket device/inode. The raw-launch guard regression also passed without starting its sentinel executable.

## Separate native control compatibility defect

The broader isolated Goal checks also found a [push-button role-name mismatch](2026-12-26_atspi-button-role-compatibility.md) with the installed AT-SPI 2.60 library. The adapter now normalizes numeric push-button roles for both tree traversal and Collection lookup. This is separate from restoring application registration on the repaired bus.

## Identity menu settlement

In a later registered desktop session, copying the canonical chat ID from the sidebar context menu returned before the menu and its Copy submenu closed. While both menus remained visible, the background accessibility tree exposed neither the selected sidebar row nor the Goal controls. In one observation the menus closed after approximately 3.6 seconds. The helper now waits for visible menus to close and checks that an originally selected row remains selected before returning the copied ID. It fails on timeout or lost foreground ownership and does not send Escape. This fixes the observed identity-menu race; it does not establish that the Goal control is present or that a Goal was resumed.
