# Provider delivery boundaries before 1.2

Reviewed on 2026-12-11: six local commits after `710296944dab4e457bfba1eda07fe5557e13ce94`, originally ending at `1f7b7f6be98c4c355ea7381dff84f3acb54eb8d5`. This document preserves reusable findings, not the task's progress log.

## Assessment

The provider additions use the existing discovery, delivery, queue and monitor layers consistently. Keeping provider-specific quota limits separate is sound. Exact OpenCode API admission is preferable to waiting for an entire model turn. The implementation also documents where live provider verification was unavailable.

The work was not ready to release unchanged. Several tests repeated implementation assumptions instead of modeling the native provider or GTK contract. This hid incorrect Gemini profile routing and metadata handling, a fallback lock lifetime error, lost delivery policies and a double-click handler that could not receive its test's invented event shape. Happy-path coverage was substantially stronger than lifecycle, restart, revocation and native-contract coverage.

## Persistent policy and ownership

Session validation returns provider facts, not the user's saved delivery policy. A monitor MUST restore actions, custom messages and limits after validation. Started queued chats also retain their tracking key so allowances remain attached to the original queued task. Successful reads of an empty recipient list MUST stay empty; missing or unreadable live settings MUST NOT authorize delivery through an earlier snapshot.

No-shared-quota monitors previously kept handled turn fingerprints in a local set. A settings restart or recovered checkpoint could forget them and repeat the same uncertain delivery. `WatchState.noquota_attempts` now stores the last attempted activity timestamp per target. The worker checkpoints the attempt before sending and removes it only for a proven retryable failure. This favors avoiding duplicate sends after an interrupted attempt; manual inspection may be needed when a worker stops between checkpointing and actual submission.

Elapsed silence is not proof that a turn finished. An OpenCode V2 session with a recorded user turn and no idle timestamp remains busy even after 120 seconds. Follow-up queues require `Idle` or `Saved`, not merely a state other than `Running`; an error is not successful completion. OpenCode `run` and `attach` processes participate in owner detection. Muse attach references can be names rather than UUIDs, so an unresolved name in the same project is an unknown owner, not proof of a different chat.

Regression coverage: [monitor and follow-up safety](../../tests/test_noquota_watch.py), [OpenCode catalog identities](../../tests/test_opencode_catalog_review.py), [Muse attach ownership](../../tests/test_muse_attach_owner.py).

## Provider storage and prompt admission

- Gemini's `GEMINI_CLI_HOME` is the parent home directory; the CLI adds `.gemini`. Passing an already resolved `.gemini` directory redirected real continuations into a nested profile. Discovery and child environments now distinguish the home root from the storage directory. See the [upstream configuration contract](https://github.com/google-gemini/gemini-cli/blob/main/docs/reference/configuration.md#environment-variables).
- Gemini JSONL metadata updates such as `$set.lastUpdated` follow message records. They MUST NOT replace the last message when classifying quota errors. Legacy JSON stores records inside `messages`, not as standalone lines. Admission requires a new user record; file growth alone can be a metadata update.
- Legacy OpenCode JSON discovery and validation MUST agree on the endpoint layout and exact session ID. Multiple legacy sessions must not make a valid chat ambiguous. Session-derived directories need distinct project identities so a picker keyed by ID does not overwrite the stored worktree.
- The OpenCode CLI fallback's session claim has one owner. Ownership transfers to the fallback worker and remains there until its process exits. Closing it again in the API caller caused invalid-descriptor errors and could release a still-running job's claim.
- OpenCode CLI prompt words MUST follow `--` so prompt text such as `--session` cannot redirect the run. The old CLI joins words and cannot preserve arbitrary whitespace. The fallback now rejects prompts it cannot preserve rather than silently normalizing them. API delivery remains the faithful multiline path.

Regression coverage: [Gemini](../../tests/test_google_ai.py), [OpenCode admission and fallback](../../tests/test_opencode.py), [project identities](../../tests/test_projects.py).

## Native interface tests

GTK sends double-clicks as `Gdk.EventType.DOUBLE_BUTTON_PRESS`, not a normal button event with a `count` attribute. The old direct-call fixture invented the latter and passed even though native double-click reset did not work. The regression now uses `Gdk.EventButton`, checks grab release, clears hover styling and exercises keyboard resizing. See [queue UI tests](../../tests/test_followup_queue_ui.py).

A dashboard provider also has per-target action statistics. Its `Used: 0` send counter is not a shared account-quota observation. The Gemini GUI test now checks the explicit no-shared-quota explanation instead of incorrectly rejecting these action statistics. Theme-switching tests must run without a forced `GTK_THEME`. Xvfb pointer tests need a valid window manager, but active-window warnings alone do not identify the cause of failed clicks.

GTK notebooks use inactive pages when calculating natural size. The queue page's unbounded natural-height propagation made the enclosing `fit-second` pane allocate almost all height to the editor. A fresh 1440-by-980 dashboard gave the recipient list only 60 pixels, clipping the second target and making pointer tests click the editor underneath it. Bounding the outer queue scroller's natural size restores recipient-list space. The inner list keeps its independent five-row fit and drag height; overflowing queue content remains scrollable. The queue regression now checks recipient-list space as well as list allocation, and existing expanded-preview and pointer-selection tests exercise the previously clipped targets.

Initial pane restoration is asynchronous. Resize tests MUST wait for `WindowLayout.ready` before measuring an initial editor height; a fixed 200ms event pump does not establish that restoration finished. One duplicate Release job failed its editor-height comparison while the same source passed CI and the complete local GTK suite. That failure did not log the measured heights, so its exact allocation delta cannot be reconstructed. The resize test now waits for readiness, retains the original size assertions and reports the measured heights if the comparison fails again.

The subsequent [provider-button wrap investigation](2026-12-11_provider-button-layout-synchronization.md) reproduces a separate fixed-pump allocation race from issue 2 and documents its bounded geometry barrier. It supersedes the earlier uncertainty about whether that test can inspect stale native layout, without claiming to reconstruct the original CI frame sequence.

Terminal cancellation tests must check removal of the terminal countdown, not absence of the word `remaining` everywhere: dashboard send allowances also use that word. This distinction keeps wrapped-terminal observations separate from dashboard recovery statistics.

## Best-effort terminal observations and CI diagnostics

Terminal observation files are snapshots, not a durable event stream. `TerminalObservation.update` deliberately ignores filesystem failures so status reporting cannot interrupt a provider terminal. During the first 1.2 push, one Windows/Python 3.10 job observed `running` and `continued` but missed `waiting`; continuation and cleanup still succeeded. The same source passed that test in the Release workflow's Windows/Python 3.10 job, and the next commit's CI matrix passed. The log does not establish whether sampling, file replacement or another timing issue caused the missed state. No speculative provider behavior change is justified by that evidence. If this recurs, instrument observation-write errors and state transitions before changing recovery logic or weakening the test.

## Remaining verification boundaries

- Gemini's bounded transcript inspection applies metadata updates encountered near the head and in the tail. It does not replay the full history of old `$set`, `$patch` or rewind operations. Older summary changes outside those windows can be absent; truncated, unusual or rewritten histories need separate compatibility work.
- No shared quota endpoint means retries after grace are attempts, not confirmed recovery. New provider quota failures can create new retryable turns. A completed or uncertain attempt against an unchanged turn is not automatically replayed.
- No live authenticated Gemini verification was available. Fixtures now follow the upstream home-root and metadata-record contracts but do not replace native end-to-end testing.
- Linux desktop tests require a session bus and display server. A sandbox that prohibits local socket binding cannot run these fixtures; an isolated D-Bus/Xvfb session avoids confusing an environment restriction with a product defect. Native Wayland and Windows builds must be checked on suitable runners. Automated Windows builds do not verify interactive tray behavior.

Earlier provider details remain in the [OpenCode investigation](2026-12-10_opencode-v2-sessions.md) and [Gemini/Muse investigation](2026-12-10_gemini-and-muse-dashboard.md).
