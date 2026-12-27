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

## Recovery limit at that time

The shared transport was repaired, but the existing ChatGPT process had not reconnected. No supported way to force that reconnection in the existing process was verified. Closing its window alone may leave the process running. The later restart and live result are recorded below.

Do not treat a recreated socket, a tray controller response, or passing synthetic tests as proof of live Goal delivery. The earlier [direct connection investigation](2026-12-20_direct-goal-accessibility.md) still applies when an application already has a verified private listener; this process had none.

## Isolation validation

The packaged regression passed through the enforced GUI runner. A read-only check before and after the full runner confirmed that the repaired login bus advertised the same address and retained the same filesystem socket device/inode. The raw-launch guard regression also passed without starting its sentinel executable.

## Separate native control compatibility defect

The broader isolated Goal checks also found a [push-button role-name mismatch](2026-12-26_atspi-button-role-compatibility.md) with the installed AT-SPI 2.60 library. The adapter now normalizes numeric push-button roles for both tree traversal and Collection lookup. This is separate from restoring application registration on the repaired bus.

## Later recurrence with a reachable bus

A later 2026-12-26 manual Goal attempt for a quota-stopped chat failed before activation. Its persisted Goal was `usageLimited`, with no token budget. Its saved message and Goal actions remained disabled. No Goal action was sent during that failed attempt.

The verified same-user desktop process, PID 457627, started at 04:20 and had no accessibility launch flag. The current accessibility bus was reachable, its socket existed, and `IsEnabled` and the toolkit accessibility setting were true. Registry enumeration found no registration for that process or its ChatGPT descendants, and scoped direct-listener discovery found no listener. This is distinct from the earlier missing socket. The reason for the absent registration is unproven; absence of the launch flag alone does not establish cause.

Read-only inspection found no desktop-owned candidate in the known shared-daemon socket directory. The installed app-server schema has Goal get, set, and clear methods but no dedicated resume method. The desktop's own status setter also updates its conversation state, so a separate server's setter is not established as equivalent. Do not write the Goal database or infer successful delivery from a status change alone. A prior [relaunch with the accessibility flag](2026-11-07_missing-accessibility-bus.md#registration-confirmed-after-the-accessibility-enabled-relaunch) yielded a registered desktop in that session. A full desktop restart can affect other running chats and requires coordination with the user.

A per-user `chatgpt.desktop` override was installed with `--force-renderer-accessibility=complete` added to the existing `Exec` command. It affects future launches through that desktop entry, not the current process or direct executable launches. It can shadow future package changes to the system desktop entry. To roll it back, remove the override only after confirming that it is still the exact generated file and does not contain later user changes. At installation the app had not been restarted, so the override’s effect was unverified. A later process command-line check did not find the flag, so the later registration cannot be attributed to it.

## Identity menu settlement

In a later registered desktop session, copying the canonical chat ID from the sidebar context menu returned before the menu and its Copy submenu closed. While both menus remained visible, the background accessibility tree exposed neither the selected sidebar row nor the Goal controls. In one observation the menus closed after approximately 3.6 seconds. The helper now waits for visible menus to close and checks that an originally selected row remains selected before returning the copied ID. It fails on timeout or lost foreground ownership and does not send Escape. This fixes the observed identity-menu race; it does not establish that the Goal control is present or that a Goal was resumed.

## Goal feature setting and later live result

In a later registered desktop session, the exact chat was selected and its menus had settled, but the Goal control was absent. The desktop configuration did not enable `features.goals`. The user authorized enabling this setting and a full desktop restart. After the setting was enabled and the verified old desktop process exited, the new desktop registered with AT-SPI. The exact-chat probe then exposed one visible, enabled Resume goal button. This observation does not isolate whether the setting, the restart, or another change caused the control to appear. It is distinct from the original missing socket and the subsequent absent application registration.

The normal strict Goal-only action then reported acceptance without uncertainty. The persisted Goal status changed from `usageLimited` to `active`; its identity, objective and budget remained unchanged. The saved Recharge configuration also remained byte-identical. An independent exact-chat desktop snapshot reported both the task and native Goal as active. This verifies an active task after acceptance; it does not establish completion or increasing token usage.

## Null owner Goal status

A desktop owner can return a null Goal while the persisted Goal remains active. A null owner snapshot alone does not verify that the Goal is absent. Recovery status reconciles a fresh persisted active Goal only when its full identity matches the Goal selected for the operation. The `goal_current` flag still describes the owner view and remains false when that view has not loaded the Goal. An unavailable Goal read is reported as unavailable, not as verified absence.

For bounded Goal recovery after a confirmed Message, see [Goal recovery continuations](../architecture/2026-12-27_goal-recovery-continuations.md).
