# Live message settings and worker identity

## Required behavior

Editing default or per-target custom text, switching inheritance, arming/rearming a one-use custom message and normalizing a consumed token must not replace a running monitor, reset its quota/grace cycle, replay completed actions, or display Reloading. These changes persist immediately. The next delivery attempt reads the latest saved default and the matching target's custom text/token from one settings snapshot. An attempt already in progress keeps its snapshot; a newer edit remains available afterward.

## Separate worker identity from delivery data

`tray_control.watch_settings` retains the full protocol snapshot for compatibility. `watch_restart_settings` is the shared projection used by the tray's restart decisions and the dashboard's pending/reload display. It excludes default/custom text and one-use tokens while retaining routing, target actions, per-target/global limits and quota timing. Changes to those structural settings still restart the worker normally. Extend both this projection and the delivery snapshot together when adding a new live message setting.

A tray-managed `WatchConfig.settings_provider` reads the saved `AppConfig` at delivery time. It replaces only the already-selected target's message fields by stable key. Routing, enabled actions and target limits stay with the worker until structural changes are applied; removed/disabled targets are not sent to. Separately launched watches with explicit CLI options keep their supplied configuration.

A current tray advertises `live_messages`. The editor saves live-only changes without sending a reload command. The dashboard's monitor label compares the same structural projection as the controller, so the interval before the next status response cannot falsely display Reloading. The custom-message save indicator confirms persistence and explains delivery-time pickup. An older running tray remains a compatibility boundary and must be fully exited and reopened to gain this behavior; closing only the dashboard leaves its tray process running.

## Empty drafts and one-use safety

Empty effective messages with remaining allowance defer delivery while quota checks continue. A draft is not a completed recovery: the target remains pending, its grace deadline and verified actions remain intact, and valid text can be sent on a later check. Goal-only targets and exhausted message allowances retain their existing rules. A saved On request already waiting for an invalid startup draft resumes when the text becomes valid; this is distinct from replacing an active worker.

`EmptyMessageDraft` also preserves retryability if another sender consumes a one-use token between preflight and atomic reservation while its default fallback is empty. Definitive validation does not reserve an allowance or consume a recovery cycle. Accepted/uncertain one-use claims remain consumed, newer tokens are preserved, and uncertain delivery still cannot be automatically replayed. See [one-use custom messages](2026-11-06_one-use-custom-messages.md) for the transaction and accounting contract.

## Failure mechanism and regression contract

The earlier default-only callback left custom overrides in the worker's startup snapshot and in the restart signature. Excluding only default text prevented its direct controller restart, but the GUI still compared full dictionaries and showed a transient Reloading state. Custom edits and token normalization still replaced workers. Removing those fields from comparisons alone would have produced stale custom sends, so restart classification, live delivery and presentation must change together. Empty drafts could also be marked nonretryable and finish a pending cycle.

`test_live_message_editing_ui` types into both GTK editors through X11 and connects them to the real tray socket, controller, quota worker and allowance/one-use sender, with only provider/transport calls replaced by fixtures. It checks every rendered monitor transition, absence of reload commands, stable worker/stop/state identity, unchanged grace, latest delivered text and one-use normalization. `test_live_message_controller` preserves structural-limit restart coverage and checks paused-draft resumption. `test_live_default_message` covers custom/inherited pickup, one-use/in-flight edits, blank drafts, completed Goals, stable routing/actions/limits and a concurrent one-use claim with empty fallback.

The editor and custom-controller regressions both fail against the previous unchanged source: the editor displays Reloading, and the controller sets restarting on its first custom edit. These are behavior checks rather than tests that merely inspect the new helper. Existing CI discovers the unit tests normally and runs the editor check in its Linux GTK job. No user-chat message is needed for this coverage.
