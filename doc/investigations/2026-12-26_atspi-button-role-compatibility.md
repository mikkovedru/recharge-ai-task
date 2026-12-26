# AT-SPI push-button role compatibility

## Confirmed compatibility defect

On the system with `gir1.2-atspi-2.0` version `2.60.4-0ubuntu0.1`, `Atspi.Role.PUSH_BUTTON` remains numeric role 43, but `Atspi.role_get_name(Atspi.Role.PUSH_BUTTON)` returns `button`. Recharge's native Goal controls use the established `push button` name. The exact upstream version that changed the name was not investigated.

The mismatch broke both paths for finding a control. Tree traversal returned `button`, so existing control comparisons missed it. Collection query construction could not map `push button` back to its numeric role and returned no optimized query. The real synthetic GTK protocol test could no longer find its button, and three Collection regressions also failed.

## Compatibility boundary

The scoped AT-SPI adapter now maps the numeric `PUSH_BUTTON` role to the stable internal name `push button`. Both `Accessible.getRoleName()` and Collection role-bitset construction use this mapping. Other roles retain their library names. This preserves existing Goal, sidebar, menu and accessible window-input matching without requiring each caller to handle library-specific aliases.

Regression data covers libraries that return either `push button` or `button`, for both traversal and Collection bitsets. The existing real GTK protocol test verifies scoped native button discovery and invocation against the installed library. Existing owner validation, cross-application reference rejection, bounded waits and no-action-replay rules remain in force.

This defect is separate from the [missing accessibility socket](2026-12-26_goal-accessibility-socket-loss.md). Normalizing a role cannot expose controls in an application that has not registered or opened a direct listener. Live Goal delivery remains unverified until the existing ChatGPT process reconnects to the repaired bus.

## Related code and tests

- [Scoped adapter](../../recharge_ai_task/scoped_accessibility.py)
- [Native protocol and compatibility regressions](../../tests/test_scoped_accessibility.py)
- [Goal UI](../../recharge_ai_task/desktop_goal_ui.py)

## Verification

The isolated native accessibility and Goal suite passed 274 tests, with 6 live-backend opt-in cases skipped. This includes the previously failing real GTK fixture and Collection regressions, plus both role-name compatibility variants. The Linux executable was rebuilt, and the packaged startup/controller check passed under the enforced runner. The live accessibility address and socket inode were unchanged across that check. These tests do not verify a live Goal in the currently unregistered ChatGPT process.
