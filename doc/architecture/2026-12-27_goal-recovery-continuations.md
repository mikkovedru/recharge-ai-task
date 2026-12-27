# Goal recovery continuations

## Scope

Codex automatic Goal recovery uses the selected thread's native desktop controls. The desktop owner remains responsible for activation. The recovery worker can read persisted Goal state, but it does not write Goal databases or start replacement Goals.

## Bounded retry after a confirmed message

When a selected Goal action fails before activation and the separate Message action is accepted, the watch state records the accepted Message in `completed_actions`. A Goal continuation record stores only the profile, exact Goal identity and budget fingerprint, start time, deadline, next due time and retry count. It does not store the accepted Message text or raw provider exceptions.

The worker schedules five Goal-only retries using delays of 5, 10, 20, 30 and 30 seconds, with a 120-second window from the accepted Message. It checks the same profile and exact Goal identity before each retry. A matching active Goal completes recovery without a Resume action or another allowance reservation. A changed Goal, a protected or paused state, disabled/removed target, uncertainty, retry cap or expired window ends the continuation. Failed or uncertain Goal work is not added to `completed_actions`.

The continuation is saved with the existing watch checkpoint. The accepted Message remains complete after a worker restart. Due-time waits are clamped to the next Goal retry, and Goal-only attempts run before quota polling so a long quota interval does not delay them.

Manual Send now uses the same Goal-only checks in a short-lived background worker. It keeps no Message text and does not persist across application restart. Closing the picker or changing the relevant selection and settings cancels its pending retries. An attempt already in progress still uses the normal identity, desktop ownership, focus and allowance checks.

## Owner snapshots and persisted Goal status

An owner snapshot can contain explicit null Goal fields while the matching Goal exists in persisted state. `goal_current` describes the owner's hydrated conversation state. It is not proof that no persisted Goal exists. Status projection keeps a known persisted status when the owner snapshot has no current Goal; when neither source can confirm a Goal, it reports Unavailable.

For native recovery, a persisted active Goal can reconcile a null owner snapshot only when its profile and complete Goal identity still match. This preserves the distinction between persisted Goal existence and owner hydration. Activation of a stopped Goal still requires the existing exact-chat native control and verification path.

See [the Goal socket and owner-state investigation](../investigations/2026-12-26_goal-accessibility-socket-loss.md) for the earlier accessibility and desktop snapshot limits.
