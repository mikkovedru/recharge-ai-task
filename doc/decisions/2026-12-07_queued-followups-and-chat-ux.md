# Queued Follow-Up Messages/Goals and Distinct Chat Presentation

- **Date:** 2026-12-07
- **Scope:** Ordered per-chat follow-up messages and goals (`followup_queue.py`, `watch.py`, `tray.py`, `recipient_ui.py`, `target_ui.py`) and visual separation between a chat's current work/recovery, its queued follow-ups, and duplicate window/new-chat entries.

## Problem

1. **Queued follow-up messages and goals:** Users need to queue one or more follow-up messages or goals to run automatically after a chat's current turn or active goal finishes, across providers that differ in whether they offer a native queue API.
2. **Indistinguishable list items for the same chat:** Placing queued signals as separate flat rows makes one chat appear multiple times in the list and blurs the line between active work and queued next steps. Separately, desktop `window` targets enriched with the active chat's title, project, and timestamp (for example in Antigravity Desktop) and queued `new_chat` entries previously rendered identically to chat-ID rows whenever technical columns were hidden.

## Verified Provider Capability Matrix

Each provider was verified against the installed binaries and local schemas on 2026-12-07 before designing the dispatch architecture.

| Provider | Native follow-up message queue | Native follow-up goal queue | Live status source | Recharge strategy |
| --- | --- | --- | --- | --- |
| **OpenAI Codex (`thread`)** | Yes: `thread/queue/add` and `thread/queue/list` on the shared daemon (`experimentalApi: true`), backed by `queue_1.sqlite` (verified on Codex 0.174.0). | No: `thread/goal/set` holds a single active/paused goal slot per thread. | `DesktopIPC.status_snapshot()` (`threadRuntimeStatus` + `threadGoal`) and `NativeGoals.get()`. | **Hybrid:** Push `message` + `after_turn` items natively while the thread is `active` (or immediately after Recharge confirms starting a non-goal prompt turn). Reconcile via `thread/queue/list` before dispatching subsequent watched items. Watch live state for `goal`, `after_goal`, offline/older Codex fallback, and idle threads. |
| **Google Antigravity (`session`)** | No headless follow-up queue RPC (`agy acp` exposes `resume`, `close`, `load`, `list`, `additionalDirectories`, `fork`; `agy --print` is single-turn). | No: single active `/goal` accumulator per conversation. | `validate_session()` (`conversation_summaries.db` `status`, `read_goal_status()`) + `active_session()`. | **Recharge-managed watching:** Dispatch via `continue_session(..., manual=True)` once `task_status in {"Idle", "Saved"}`, no in-flight continuation is running, and (for `after_goal` or `goal`) `goal_status in {"Complete", "No goal"}`. Goals prepend `/goal `. |
| **Claude Code (`session`)** | No (`claude --resume --print` is single-turn). | No native Goals API. | `validate_session()`, `active_session()`, `Open in Claude Code` check, and transcript `mtime` settle window (`5s`). | **Recharge-managed watching:** Dispatch messages via `continue_session(..., manual=True)` once idle and settled. |
| **Muse Code (`session`)** | No (`muse exec --session-id --json` is single-turn). | No native Goals API. | `validate_session()`, `active_session()`, and transcript `mtime` settle window (`5s`). | **Recharge-managed watching:** Dispatch messages via `continue_session(..., manual=True)` once idle and settled. |
| **Gemini CLI** (updated 2026-12-10) | Watched: Recharge sends the next message once the saved session is idle. | No native Goals. | Dashboard chat status from Gemini storage. | Supported; see [2026-12-10_gemini-and-muse-dashboard.md](../investigations/2026-12-10_gemini-and-muse-dashboard.md). |
| **OpenCode** (updated 2026-12-10) | Watched: Recharge sends the next message once the saved session is idle. | No native Goals. | Dashboard chat status from `opencode.db`. | Supported; see [2026-12-10_opencode-v2-sessions.md](../investigations/2026-12-10_opencode-v2-sessions.md). |
| **Desktop `window` targets** | No (windows target whichever tab is open and cannot prove turn/goal completion). | No. | Window PID only. | Explicitly unsupported for follow-up queues; UI guides the user to select the chat-ID row instead. |

### Critical Verified Constraint: Codex Idle Auto-Pop

Live offline verification against `codex app-server` (Codex 0.174.0) showed that calling `thread/queue/add` on an **idle** thread accepts the submission AND immediately pops and starts it (`thread/queue/list` returns an empty list right afterward). Calling `thread/queue/add` blindly when a thread is idle, waiting for a paused/quota-stopped goal, or blocked by quota would execute the follow-up prematurely. Therefore, Recharge ONLY calls `thread/queue/add` when:

1. The thread is confirmed `active` (with no paused/stopped/blocked goal), OR immediately after Recharge confirms starting a primary non-goal prompt turn (via automatic watch delivery or manual **Send now**).
2. The item is `kind == "message"`, `trigger == "after_turn"`, and `delivery_mode == "native"`.
3. Every earlier item in that chat's queue is already `sent` or `native_queued` (preserving strict FIFO ordering).

If the Codex daemon is offline or rejects `thread/queue/add` as unsupported (`Method not found` / `experimentalApi`), Recharge automatically falls back to `delivery_mode = "watched"` without failing the item.

## Technical Architecture Decisions and Alternatives

### Chosen Design: Durable SQLite Queue + Hybrid Native/Watched Dispatch

- **Storage:** Per-user SQLite database at `<config_dir>/followups.sqlite` (`followups` table indexed by `(target_key, position, created_at)`). Claims use `BEGIN IMMEDIATE` transactions with `owner_pid`. A dead `owner_pid` on a `dispatching` row recovers automatically to `uncertain` so a crashed worker can never double-send.
- **Strict FIFO ordering and cooldown:** `process_followups()` dispatches at most one watched item per chat per poll cycle, halts a chat's queue whenever an earlier item is `failed` or `uncertain` until the user retries or deletes it, and enforces a post-dispatch cooldown (`15s` default) so a just-sent item has time to flip provider state to `Running`.
- **Follow-up-only monitoring:** `AppConfig.monitored_targets()` includes targets with active primary signals OR pending follow-ups. Editing or adding follow-ups on an already-monitored provider is read live from `followups.sqlite`; adding the first follow-up on a previously unmonitored target/provider brings it into monitoring automatically.
- **Stale completed-goal handling for Codex follow-up goals:** When setting a new queued Goal on a Codex thread that previously completed an older goal, `NativeGoals(experimental=True)` writes `thread/goal/set` (`status="paused"`, `origin="user"`), verifies persistence, and activates it through `recover_target()`. `recover_target()` checks `snapshot.get("goal_current") is False` so a cached `completedThreadGoal` cannot mask the newly persisted paused goal.
- **Honest delivery logging:** Every native push (`native_queue`) and watched dispatch (`followup_prompt`, `followup_goal`) writes explicit outcomes to `ActivityLog`. Confirmed failures and `DeliveryUncertain` log `failed`/`uncertain` (`level="error"` -> red), never false green success.

### Technical Alternatives Considered

1. **Alternative T-A: Store follow-ups inside `config.json` (`Target.followups` list):** Rejected. `config.json` is rewritten atomically by the GUI on every preference change; concurrent status transitions by the background watch worker (`queued` -> `dispatching` -> `native_queued` -> `sent`/`uncertain`) would race with GUI saves and risk lost updates or duplicate dispatches. Separate SQLite storage matches the proven pattern of `new-chats.sqlite` and `delivery.sqlite`.
2. **Alternative T-B: Always watch status in Recharge and ignore Codex's native queue:** Rejected. When Codex is already executing a turn or Recharge just started one, pushing consecutive after-turn messages into `thread/queue/add` lets Codex run the follow-up immediately upon turn completion with zero polling latency (instead of waiting up to `poll_seconds` = 30s).
3. **Alternative T-C: Always push to Codex `thread/queue/add` immediately on Add:** Rejected because of Codex's confirmed idle auto-pop behavior and single-goal-slot limitation. Pushing when idle or while quota is exhausted would start work immediately instead of queuing it.

## UI/UX Design Decisions and Alternatives

### Chosen Design (Alternative C): Unified Chat Card with Separated Follow-Up Strip + Bordered 2-Tab Editor + Row Kind Badges

1. **Strictly one row per chat in `Available chats`:** Follow-ups never spawn separate rows in the chat table. Instead:
   - Non-chat targets show an explicit inline prefix tag in the **Title** column even with technical columns hidden: **`[Window]`** (amber) for desktop windows and **`[New chat]`** (blue) for queued new chats. This immediately separates an Antigravity/Codex/Claude window row from its matching chat-ID row even when both share the same title, project, and timestamp.
   - Chats with pending follow-ups show a trailing inline indicator **`↳ N queued`** (blue, or red with `⚠` when an item failed or is unconfirmed) on that chat's single row, plus a detailed breakdown in the row tooltip.
   - Unavailable **`Resume goal`** cells (desktop windows, Claude, and Muse rows) hide the native checkbox square (`visible=False`) and render a centered theme-adaptive **`⊘`** marker (`alpha='65%'`) with a dedicated cell tooltip explaining why Goal recovery is unavailable. This eliminates the visual ambiguity between an enabled empty checkbox and a disabled empty checkbox on both unselected and highlighted rows in light and dark themes.
2. **One grouped card with two visually separated zones in `Targets & actions`:**
   - **Zone 1 (Top: Current chat & recovery):** Displays the chat title, an explicit **`Window`** or **`New chat`** kind pill when applicable, the provider label, current recovery readiness, allowances, and custom recovery message. When current recovery actions are off but queued follow-ups are active, the badge switches from red **`⏸ Off`** to amber **`Recovery off`** and the card's health stripe stays green/yellow instead of red.
   - **Zone 2 (Bottom: Indented Follow-Up Queue Strip):** Shown only when the chat has at least one follow-up item. Separated from Zone 1 by a horizontal divider and indented with a distinct blue left accent rail (switching to red on error/uncertainty) and tinted surface contrast-tuned for both light and dark themes. Displays **`↳ Queued next (N) · Native Codex / Hybrid / Auto-watch`**, up to 3 compact numbered previews (`#1 [Message · After turn] ...: Queued`), and a **`Manage`** shortcut button that jumps straight to the follow-up editor tab.
3. **Bordered 2-tab Target Details Editor:** Keeps `Send now`, the transfer arrow, and the count-reset buttons always visible above a bordered `Gtk.Notebook` (`target-editor-tabs`) with two clearly framed pages:
   - **Tab 1 (`Current recovery`):** Exact existing per-target limits, custom message toggle, one-use toggle, and resizable recovery message box.
   - **Tab 2 (`Queued next` / `Queued next (N)`):** Provider capability banner, scrollable ordered queue list with **Up (`↑`)**, **Down (`↓`)**, **Push to Codex now (`⚡`)**, **Retry (`↻`)**, **Edit (`✎`)**, **Delete (`🗑`)**, and **Clear finished** controls (every control has hover tooltips with hotkeys in `()`), plus a resizable composer supporting `Message` / `Goal`, `After current turn` / `After current goal`, Codex native-queue toggle, and `Ctrl+Enter` to add/save (`Esc` to cancel edit).

At compact dashboard heights, the queued page keeps the banner and list heading close to the list so the first five rows remain visible in the initial viewport after the page headers. The list auto-fits those rows using each row's preferred height at its allocated width; additional rows scroll. A user-sized list height remains in effect across refreshes and window resizes until the divider resets it to fit.

### UI/UX Alternatives Considered

| Alternative | Description | Trade-offs and Decision |
| --- | --- | --- |
| **Alternative A: Flat separate rows per queued signal** | Show each queued follow-up as its own row in `Available chats` or `Targets & actions` alongside the main chat row. | **Rejected.** Directly causes the multi-item-per-chat confusion reported by the user: duplicate titles clutter both lists, sorting separates a chat from its queued steps, and execution order is hard to read. |
| **Alternative B: Separate top-level "Queued follow-ups" tab or third column** | Move all queued follow-ups across all chats into a global queue tab or third pane. | **Rejected.** Disconnects a chat's next queued steps from its current status/recovery card, forces constant context switching between tabs to see everything scheduled on one chat, and violates the `1120x820` minimum dashboard width/height budget if added as a third pane. |
| **Alternative C: Unified chat card with visually separated Follow-Up Strip + bordered 2-tab editor + row kind badges (Chosen)** | Keep strictly one row/card per chat; visually divide Current work (top) from Queued next (indented accented bottom strip); use bordered tabs for editing Current recovery vs Queued next; badge `[Window]` and `[New chat]` rows explicitly. | **Chosen.** Solves both the duplicate-row problem and the current-vs-queued distinction in place, keeps cards compact when no follow-ups exist, preserves all existing controls and `<= 1120x820` responsiveness, and works cleanly with keyboard and mouse in light and dark themes. |

## Related Documentation

- [Unified provider discovery and recovery](../architecture/2026-11-07_unified-provider-chats.md)
- [New chat creation](../architecture/2026-12-01_new-chat-creation.md)
- [2026-12-07 provider audit and fixes](../investigations/2026-12-07_provider-audit-and-fixes.md)

## Queued-sequence visibility correction

The queued-sequence scroller is deliberately excluded from `show_all()` while empty. Its `Gtk.ListBox` must be shown independently during construction. Otherwise making the populated scroller visible leaves its child list hidden: stored items and card previews exist, but the Queued next tab and Manage show no message rows. The list is now shown explicitly; empty-state visibility remains controlled by the parent scroller. A native regression verifies mapped rows, saved text, correct chat scope and the visible sequence after an actual pointer click on Manage.

When a target has an unfinished follow-up sequence, the presentation puts its effective main message at `#1` in both the compact target-card strip and the Queued next list. The effective text includes the inherited default when no custom text is saved. The row marks the original as Off when the main message action is disabled. Persisted follow-ups keep their existing SQLite rows and dispatch order; their visible sequence numbers start at `#2`, including failed, uncertain and provider-queued records. The old expanded custom-message preview is hidden on the card while the sequence is unfinished, so the main message appears once there. Its Edit button opens Current recovery. Sent-only history does not add the original row. When no unfinished follow-up exists, the card keeps its existing custom-message preview. The main message is presentation-only in the sequence and is never copied into `followups.sqlite`.

## Target removal and local queue ownership

Removing a target clears its custom message and all local follow-up records before removing its action-list membership. The cleanup uses a target-scoped `BEGIN IMMEDIATE` transaction and bumps the queue revision so card and timeline projections refresh. This includes completed sent rows; other chats' queues are untouched. A live `dispatching` item blocks removal without partially deleting its queue.

Submitted (`native_queued`) and uncertain entries require an explicit stop-tracking confirmation as part of target removal. Clearing local records cannot cancel work already held by a provider. The dialog and resulting warning say this directly. The transaction rechecks live dispatch and whether submitted or uncertain entries require stop-tracking consent after the UI snapshot. A newly claimed send blocks removal. [Store tests](../../tests/test_followup_queue.py) cover scope and transaction guards; [native UI tests](../../tests/test_followup_queue_ui.py) cover actual removal, cancellation, confirmation and preserved other targets.

## Queued-sequence viewport sizing

Automatic sizing uses the first five actual rows at the allocated list width. Cancellation badges and status details can wrap and make rows different heights. Width changes recalculate the fit; a manually resized viewport remains fixed until the divider is reset. The default target/editor divider gives the active queue tab enough space for those rows where the window permits. Saved and manually adjusted divider positions remain authoritative; double-click the divider to fit the active tab again. The containing tab still scrolls when the window or a saved pane position cannot show all rows.
