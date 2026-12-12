# Desktop app-tools routing compatibility

## Confirmed failure

ChatGPT desktop `26.1209.22210` no longer listens on `$CODEX_HOME/ipc/ipc.sock`. A stale socket remained on the affected Linux machine and refused connections. The running desktop's installed JavaScript no longer contained `thread-owner-discovery` or `thread-follower-start-turn`. Restarting through a deep link cannot restore a removed router.

The replacement desktop router listens on `/tmp/codex-app-tools-<uid>/*.sock`. It uses four-byte native-endian JSON frame lengths (little endian on the supported Linux x86_64 platform) and JSON-RPC `tools/list` and `tools/call`. The catalog advertises `codex_app.read_thread` and `codex_app.send_message_to_thread`. Metadata-only reads of this task succeeded through the live router. No live message was sent during investigation.

## Compatibility boundary

[DesktopIPC](../../recharge_ai_task/codex_ipc.py) retains the legacy protocol. Only a missing or refused canonical profile socket triggers [DesktopTools](../../recharge_ai_task/desktop_tools.py). Permission errors and incompatible legacy handshakes remain visible failures. Discovery also probes the replacement when no legacy socket exists.

App-tools discovery requires a private same-user directory and socket, checks kernel peer credentials, verifies the desktop executable, and compares the peer's `CODEX_HOME` with the selected profile. It does not collect credentials. Metadata must match the exact local Codex chat ID and contain a supported task status. Responses are bounded to 8 MiB with deadlines. Requests never override model, permissions or workspace settings.

`read_thread` does not expose native Goal state. Persisted Goal status remains the guard for paused/completed goals. Missing Goal schema stays unknown, which blocks automatic delivery through the existing status checks. The app-tools API has no native Goal activation method, but the updated desktop still exposes its native Resume/Pause Goal controls. Goal recovery now uses those controls with read-only persisted Goal verification, as described below. Message continuation and native Goal activation remain separate actions.

Message calls use the selected chat ID and local host. The adapter requires a successful result and acknowledgement of that chat ID. Any unconfirmed result becomes `DeliveryUncertain`, so automatic retry cannot duplicate a possibly accepted message. Message wire requests and acknowledgement failures are tested with a local fake router. Actual delivery and active-turn behavior on the new desktop remain unverified; the app-tools API controls whether active input is steered or queued.

## Maintenance

These are private desktop APIs. Additive metadata fields are tolerated; incompatible consumed status fields fail visibly. Regression coverage in [test_desktop_tools.py](../../tests/test_desktop_tools.py) covers missing/refused legacy sockets, replacement discovery, exact identity and host checks, profile isolation, persisted Goal guards, fragmented frames and uncertain acknowledgement. Existing legacy router tests continue to apply.


## Goal recovery without the shared daemon

The user's 2026-12-12 log confirmed independent outcomes: the replacement router accepted the message, while Goal recovery failed before activation because `NativeGoals` still required the removed shared daemon. The initial compatibility change also blocked `DesktopIPC.resume_goal` on the new transport. Absence of a Goal method in the app-tools catalog did not establish absence of the native UI control; inspection of the installed webview confirmed that Resume/Pause Goal still invokes the desktop owner's Goal setter and updates its cached state.

[NativeGoals](../../recharge_ai_task/goal_control.py) now prefers the existing same-profile daemon and otherwise reads the newest numeric `goals_*.sqlite` database with SQLite `mode=ro`. The full `thread_goals` schema is required; an incompatible newer schema is never replaced with an older snapshot. Reads select the exact thread ID, normalize persisted `usage_limited`/`budget_limited` statuses, and convert millisecond timestamps to the backend's integer seconds. The persisted Goal ID and original millisecond creation timestamp remain additional identity guards against replacement within the same second.

Activation still uses the [native helper](../../recharge_ai_task/desktop_goal_ui.py) in the verified desktop socket peer. It must verify the selected canonical chat ID, find one enabled Resume Goal button and observe Pause Goal afterward. Fresh persisted reads must confirm activation, unchanged identity/objective/budget and nondecreasing accounting. Post-action failures remain uncertain. Neither the database reader nor a separate app-server process sets Goal state. Creation and native queue RPCs still require their daemon; the fallback exposes only Goal reads.

Regression coverage exercises the replacement socket, missing daemon, native-helper dispatch, persisted activation checks and no prompt delivery for a Goal-only action. It also covers paused/completed/budget-limited Goals, malformed data, new unknown schemas, same-second Goal replacement and decreasing accounting. Live read-only access to the reported webcam chat's quota-stopped Goal succeeded. Live activation remains unverified pending explicit approval of the saved webcam Goal; native controls are now exposed by [on-demand attribute reads](#on-demand-renderer-accessibility). No live Goal was clicked. See the [accessibility investigation](2026-11-07_missing-accessibility-bus.md#2026-12-12-gui-test-launch-isolation) for the test-session repair and isolation constraint.


## Restarted desktop with no renderer controls

After the user reported a restart, the replacement router belonged to a new desktop PID, and that PID was registered on the repaired accessibility bus. The process had no accessibility launch flag. Its only accessible frame had no children, so no sidebar rows or native Goal controls were exposed. The exact-chat navigation attempt stopped without clicking Resume or changing the persisted Goal. This is a renderer-availability blocker, separate from the now-working router and Goal database reader.

The helper previously recognized an empty web document but missed a completely childless frame, which produced misleading sidebar guidance. Both shapes now use the same actionable accessibility diagnostic. Navigation still allows transient renderer loading within its bounded deadline; an empty window cannot authorize a chat ID or Goal action. Tests cover persistent and transient cases for both frame and document shapes.

Automatic Goal-only recovery also correctly skipped while the selected chat had an active turn. Explicit Goal-only recovery reached native navigation but stopped at the empty renderer. Prompt-send and steer methods were forbidden during both live checks. Goal identity, budget and accounting were preserved, and the Goal remained quota-stopped. A subsequent app-scoped attribute read populated this same running process, so another restart was not necessary; the on-demand activation mechanism is described below.


## On-demand renderer accessibility

Chromium's [AtkGetAttributes implementation](https://chromium.googlesource.com/chromium/src/+/refs/heads/main/ui/accessibility/platform/ax_platform_node_auralinux.cc) treats extended attribute reads as a signal to enable accessibility. The initial helper queried frame state, roles and children, but did not request attributes on the frame itself. A registered, completely empty Chromium frame therefore remained empty even though the same API could activate its renderer.

A live read of `GetAttributes` on the single verified Codex frame changed its child count from zero to one. After the asynchronous renderer population, app-scoped queries found 47 sidebar rows and the native Resume Goal control, without a new launch or a settings change. This establishes that a launch flag was unnecessary for this registered process; it does not repair applications missing from the accessibility bus or prove that every Chromium release behaves identically.

`visible_frame` now requests attributes only after selecting the unique frame of the verified foreground desktop PID. Existing bounded navigation waits allow the renderer to populate. Empty-frame/document errors remain available if it does not. No global Cache.GetItems query, desktop-wide event listener, preference change or action retry was added. Regression tests verify on-demand population and prohibit attribute requests before unique-frame verification.

The automatic Goal-only check safely skipped an active turn. Explicit Goal-only activation was then rejected by automatic approval review because the saved webcam Goal could drive broad repository and GitHub actions. Prompt-send guards do not constrain the saved objective. Live activation therefore awaits explicit approval of that existing Goal's scope; no Resume action was invoked by that rejected call.
