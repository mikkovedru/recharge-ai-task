# Antigravity desktop and `agy` CLI live verification

## Problem investigated

Recharge previously treated `antigravity` as a wrapped-terminal-only provider without quota polling, saved conversation discovery, or desktop window targeting, and its Antigravity/`agy` behavior had not been tested against a real installation.

## Environment and versions

- OS: Linux Mint 22.3 “Zena” Cinnamon (`x86_64`, X11 session).
- Antigravity CLI: `agy 1.5.25` at `~/.local/bin/agy`, storing CLI data in `~/.gemini/antigravity-cli/`.
- Antigravity Desktop: Electron app (`wm_class=('antigravity', 'antigravity')`, executable `antigravity`), storing desktop data in `~/.gemini/antigravity/`.
- Date verified: 2026-12-05.

## Confirmed findings

- **Machine-readable quota (`agy usage --json`):** Running `agy usage --json` boots the CLI's local language server briefly (~8–12 seconds) and returns structured JSON with `status: "SUCCESS"`, `command.name: "usage"`, and `command.data.groups`. Observed groups are `Gemini Models` (`gemini-5h`, `gemini-weekly`) and `Claude and GPT models` (`3p-5h`, `3p-weekly`), each reporting `window` (`"5h"` / `"weekly"`), `remaining_fraction` (`0` to `1`), and RFC 3339 `reset_time`. Unstarted windows report `remaining_fraction: 1` and `reset_time: "1970-01-01T00:00:00Z"`. When a group exhausts its weekly limit (`remaining_fraction: 0` with a weekly `reset_time`), `agy` marks that group's 5-hour bucket `"disabled": true` with `remaining_fraction: 0` and omits `reset_time` completely (observed live on `3p-5h` on 2026-12-06); skipping disabled buckets prevents false `"missing a reset timestamp"` errors while preserving the active exhausted weekly window and its exact reset timestamp.
- **Independent model groups in wrapped `agy` terminals:** Because `Gemini Models` and `Claude and GPT models` have independent quotas, an exhausted weekly limit in one group (for example `Claude/GPT Weekly` at `0%` for 6 days) must not override a wrapped terminal's explicit reset time for another group. `matching_reset_at()` applies `agy usage --json` reset refinement only when the exhausted bucket matches the banner's model group or all groups are exhausted.
- **Separate CLI and desktop storage:** `agy` stores saved conversations in `~/.gemini/antigravity-cli/conversation_summaries.db` (paired with `~/.gemini/antigravity-cli/conversations/<uuid>.db`). Antigravity Desktop stores its own conversations separately in `~/.gemini/antigravity/conversation_summaries.db`. `agy conversations list` and `agy --conversation <id>` operate only on `~/.gemini/antigravity-cli/`.
- **Conversation summary schema:** `conversation_summaries` includes `conversation_id`, `title`, `preview`, `last_modified_time` (with 9-digit nanosecond fractional seconds, requiring truncation to microseconds for Python 3.10 `fromisoformat`), `workspace_uris` (JSON array of `file://` URIs), `status` (`CASCADE_RUN_STATUS_IDLE`, `CASCADE_RUN_STATUS_RUNNING`, `CASCADE_RUN_STATUS_CANCELLING`), `parent_conversation_id` (non-empty for subagents), and `killed`. `conversations_fts` (`chunk_index = -1`) stores `project` and `archived`.
- **Exact-session resumption flags and stream-json contract:** In `agy 1.5.25`, `--print` takes the prompt as its own flag value (`--print=<prompt>`), unlike Claude Code where `--print` is a boolean flag. Passing `--print --output-format stream-json <prompt>` causes `agy` to treat `"--output-format"` as the prompt and fail. The verified invocation is `agy --conversation <id> --output-format stream-json --print=<message>`. Live testing confirmed it emits `{"event":"init","conversation_id":"<id>",...}`, followed by `{"event":"step_update","step_update":{"conversation_id":"<id>","step_index":...,"state":"DONE","step_type":"user_input"}}` as soon as the prompt is accepted, and `{"event":"result","result":{"conversation_id":"<id>","status":"SUCCESS",...}}` at turn completion.
- **Interactive PTY wrapping and `-i=` launch:** Running `recharge-ai-task run --provider antigravity` against real `agy 1.5.25` was live-tested end-to-end (2026-12-06): workspace trust confirmation via Enter (`\r`), live `SIGWINCH` resize, non-ASCII UTF-8 prompt input (`Tõä_LIVE_OK`) and reply, live `TerminalObservation` creation/cleanup, non-interactive `usage` subcommand rejection, `agy -i=<prompt>` new-chat launch, `active_session()` detection while `agy --conversation <id>` is open, exact-ID `continue_session()`, and clean `Ctrl+D Ctrl+D` exit with status 0.
- **Antigravity desktop window identity:** The running Antigravity desktop app exposes X11 `wm_class=('antigravity', 'antigravity')` and process executable basename `antigravity`, allowing `discover_windows("antigravity")` and window delivery without guessing by window title.
- **Shared `~/.gemini` false-positive bug:** Because Antigravity stores both `~/.gemini/antigravity` and `~/.gemini/antigravity-cli` under `~/.gemini`, checking `~/.gemini` alone falsely reported Google Gemini CLI (`gemini`) as installed on machines with only Antigravity. Checking Gemini-specific artifacts (`settings.json`, `oauth_creds.json`, `google_accounts.json`, `tmp`) resolves this false positive.
- **POSIX PTY raw input, UTF-8, and resize defects:** `agy`'s BubbleTea TUI expects raw `\r` for Enter (confirming the trust prompt and submitting prompts), handles `Ctrl+C` directly, emits multi-byte UTF-8 glyphs, and adapts to terminal size. `pty_unix.py` previously left `ICRNL`, `IXON`, `ISIG`, and `IEXTEN` enabled on stdin (turning Enter `\r` into `\n`, which broke `agy`'s trust prompt and prompt submission), did not attach the slave PTY as the child's controlling terminal (`start_new_session=True` + `TIOCSCTTY`), decoded raw PTY chunks independently, read stdin one byte at a time before UTF-8 decoding, ignored `SIGWINCH`, and leaked descriptors on exit or launch errors.

## Implementation summary

- Added [antigravity.py](../../recharge_ai_task/antigravity.py) for `agy usage --json` parsing/fetching with a 30-second timeout and no false exhaustion rounding for tiny positive remainders (`0 < remaining_fraction < 1` clamps used percentage to `[0.1, 99.9]`).
- Promoted `antigravity` out of `TERMINAL_PROVIDERS` and wired quota checks into CLI, dashboard, tray, watch, queued new chats, and wrapped-terminal reset refinement.
- Added saved `agy` CLI session discovery in [session_catalog.py](../../recharge_ai_task/session_catalog.py) and exact-ID resume/open in [session_delivery.py](../../recharge_ai_task/session_delivery.py).
- Added Antigravity desktop window discovery in [targets.py](../../recharge_ai_task/targets.py) and [wayland_input.py](../../recharge_ai_task/wayland_input.py).
- Fixed POSIX PTY incremental UTF-8 decoding, chunked stdin forwarding, `SIGWINCH` forwarding, and FD cleanup in [pty_unix.py](../../recharge_ai_task/pty_unix.py) and [wrapper.py](../../recharge_ai_task/wrapper.py).

## Remaining limitations and unverified areas

- **Direct Antigravity desktop per-chat IPC:** Antigravity Desktop's `ConversationService` (`ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`) is injected only into shells spawned inside an active Antigravity agent turn and does not expose a documented external socket or send-message RPC for arbitrary desktop chats. Antigravity desktop targets therefore use window delivery (active focused composer), matching Claude Desktop.
- **Live quota exhaustion banner in `agy` TUI:** Live testing ran with available quota (`76%`–`99%` remaining), so an authentic live quota-exhausted TUI banner from `agy` was not observed directly. Wrapped-terminal limit parsing remains verified by PTY fixtures and conservative patterns, backed by `agy usage --json` when real `agy` is wrapped.
- **Wayland AT-SPI and Windows runtime:** Antigravity Wayland AT-SPI composer/Send controls and Windows `agy`/Antigravity window and PTY behavior were not exercised on live Wayland or Windows sessions in this check.
- **Future CLI schema changes:** `agy usage --json`, `conversation_summaries.db`, and `stream-json` fields are tied to `agy 1.5.25`; Recharge validates required fields strictly and fails visibly rather than assuming quota availability or delivery acceptance if schemas change.

## Related documentation

- [Google terminal providers architecture](../architecture/2026-11-11_google-terminal-providers.md)
- [Google and OpenCode integration requirements](../requirements/2026-11-14_google-opencode-integration.md)
- [Unified provider discovery and recovery](../architecture/2026-11-07_unified-provider-chats.md)
- [New chat creation](../architecture/2026-12-01_new-chat-creation.md)
