# Multi-provider audit and Desktop delivery verification (2026-12-07)

Date: 2026-12-07

## Scope and verified environment

This investigation audited all supported providers in Recharge AI-task against the local installations and on-disk stores present on Linux Mint 22.3 Cinnamon, plus a live failure report for Antigravity Desktop continuation delivery.

| Provider | Verified local version / store | Scope checked |
| --- | --- | --- |
| Google Antigravity | `agy 1.5.25`, `~/.gemini/antigravity/`, `~/.gemini/config/config.json`, `~/.config/Antigravity/app_storage.json` | Desktop window submit shortcut, post-send SQLite verification, ACP mode and cancellation handling |
| OpenAI Codex | `codex-cli 0.174.0`, `~/.codex/state_5.sqlite`, `~/.codex/.codex-global-state.sqlite`, `~/.codex/keybindings.json` | Global state migration, SQLite thread filtering, desktop submit shortcut, quota window parsing |
| Anthropic Claude Code | `claude 2.1.301`, `~/.claude/projects/`, `~/.claude/sessions/`, `~/.claude.json` | Transcript metadata, titles, timestamps, live session status, quota parsing, continuation acceptance, active-session checks |
| Meta Muse Code | `Muse Code 1.4.25 (1.4.25-R9361.1)`, `~/.local/share/muse/session-index.db`, `sessions/` | Session index filtering and renames, non-session subcommand filtering, JSON failure reporting, live echo integration |
| OpenCode | `opencode v2.0.27`, `~/.local/share/opencode/opencode.db` | Split limit banners after native retries, quota banners, non-interactive subcommands, saved project discovery |
| Google Gemini CLI | Not installed locally; checked against documented CLI flags and subcommands | Non-interactive subcommand validation and stale Antigravity limitation copy |

## Confirmed findings and fixes

### 1. Antigravity and Codex Desktop send shortcuts and false-green logs

- **Confirmed root cause (unsent message):** `~/.config/Antigravity/app_storage.json` stores `"sendMessageShortcut": "modEnter"` (`Ctrl+Enter` on Linux and Windows, `Cmd+Enter` on macOS). Recharge's `_send_window()` always sent plain `Return` via `xdotool`, which inserted a newline in the composer instead of submitting. `~/.codex/keybindings.json` similarly supports `{"command": "composer.submit", "key": "CmdOrCtrl+Enter"}`.
- **Confirmed root cause (false-green log):** `_deliver_antigravity_desktop()` returned success immediately after `_send_window()` exited `0`, without checking whether Antigravity recorded a new user turn in SQLite. Recharge therefore recorded green `Message: accepted` and `Signals: verified` entries even when the prompt remained unsent in the text box.
- **Confirmed secondary ACP issues:** On an inactive Desktop conversation (`1af82115`), `agy acp` resumed in `default` mode despite `userSettings.permissionPreset == "AGENT_PERMISSION_PRESET_AUTO"` in `~/.gemini/config/config.json`; when Recharge denied an unsandboxed `run_command` request, Antigravity cancelled the cascade (`CancelCascadeInvocation`). Also, `_continue_antigravity_acp()` checked total `steps` rows rather than `step_type == 14` user-input rows and did not treat `stopReason: "cancelled"` without progress as an error.
- **Fixes implemented:**
  - Read `sendMessageShortcut` from Antigravity Desktop's `app_storage.json` and `composer.submit` from Codex's `keybindings.json`. On Linux X11, live X11 event inspection confirmed that `xdotool key --clearmodifiers ctrl+Return` releases `Control_L` *before* `Return` in forward order within ~12ms (`KeyPress(Control_L)`, `KeyPress(Return)`, `KeyRelease(Control_L)`, `KeyRelease(Return)`), causing Electron/Chromium composers to ignore the shortcut even after typing succeeded. `_press_window_submit()` now holds `Control_L` explicitly in LIFO order (`xdotool keydown --clearmodifiers Control_L` -> `xdotool key --delay 40 Return` -> `xdotool keyup Control_L` in a `finally` block), while `_send_window()` types with `--delay 5` and waits at least `0.25s` before submitting.
  - Verify Antigravity Desktop window sends (both active session targets and direct Antigravity window targets matched to a Desktop conversation) against read-only SQLite `steps` (`step_type == 14`) and `conversation_summaries.db` (`last_user_input_time` or transition to `CASCADE_RUN_STATUS_RUNNING`). When the shortcut is `"modEnter"` or unconfigured and submission has not confirmed within 1.5s while the same window stays focused, try one LIFO `Control_L+Return` press. If still unconfirmed at timeout, raise `DeliveryUncertain` so `Message` and `Signals` log red (`level == "error"`) with `retryable=False`.
  - Check `step_type == 14` in `_continue_antigravity_acp()`, reject cancelled/refusal stop reasons without progress as errors, and apply the user's configured `permissionPreset` (`auto` or `accept-edits`) via `session/set_mode` when advertised while still declining interactive `session/request_permission` prompts.

### 2. Anthropic Claude Code 2.1.301

- **Confirmed defects:**
  - Real transcripts (verified on `~/.claude/projects/.../b1d83730.jsonl`) contain `<command-name>` and `<local-command-stdout>` `user` records with `isMeta=None` and out-of-order timestamps (`01:21:26.157Z` followed by `01:21:26.141Z`). Recharge could pick raw XML tags as chat titles and overwrite newer timestamps with older ones.
  - Claude 2.1 metadata types (`ai-title`, `agent-name`, `last-prompt`), project `sessions-index.json`, live `~/.claude/sessions/<pid>.json` open-session files, and `~/.claude.json["projects"]` were ignored.
  - `session_delivery.py` used a 10s timeout, waited only for turn-ending `type == "result"`, missed list-formatted `[{"type": "text", ...}]` user transcript records, hid `is_error` result messages, missed `--resume=<id>` syntax, and could falsely block delivery when Claude 2.1 non-session subcommands (such as `daemon`, `mcp`, `doctor`, or `plugin`) ran in the same folder.
  - `claude.py` iterated quota keys in arbitrary order, did not truncate sub-microsecond ISO timestamps for Python 3.10, sent Python's default `Python-urllib` `User-Agent`, and ignored `CLAUDE_CODE_OAUTH_TOKEN`.
- **Fixes implemented:** Deterministic quota window ordering, sub-microsecond ISO normalization, explicit `recharge-ai-task` `User-Agent`, `CLAUDE_CODE_OAUTH_TOKEN` fallback, XML-wrapper skipping, `max()` timestamps with `st_mtime` fallback, explicit-title priority, `sessions-index.json` + live `sessions/<pid>.json` support, `.claude.json` project loading, 45s timeout, assistant-event and list-content acceptance, `is_error` reporting, and non-session subcommand / per-PID filtering.

### 3. Meta Muse Code 1.4.25

- **Confirmed defects:** Muse 1.4.25 stores authoritative titles (`session_name`, `logged_session_name`, `effective_long_title`), timestamps (`msp_last_activity_at_us`, `updated_at_us`), and child/deleted flags (`msp_parent_session_id`, `msp_kind`, `status`) in `~/.local/share/muse/session-index.db`. Recharge previously read only `session.jsonl`, used a 10s startup timeout, missed `--session-id=<id>` and Muse 1.4.25 non-session subcommands (`sessions`, `mcp`, `config`, `trace`, `serve`, `acp`, etc.), and did not surface `run.lifecycle.failed` error payloads.
- **Fixes implemented:** Optional read-only `session-index.db` integration (PRAGMA-checked columns) alongside `session.jsonl`, 45s timeout, `--session-id=` and non-session subcommand filtering, and JSON error surfacing. Verified against the installed Muse 1.4.25 binary via `RECHARGE_AI_TASK_NATIVE_MUSE_TESTS=1`.

### 4. OpenAI Codex 0.174.0, OpenCode 2.0.27, and Google Gemini CLI

- **Codex confirmed defects:** Codex Desktop migrated global state keys (`local-projects`, `thread-project-assignments`, `thread-project-membership-host-ids`, `projectless-thread-ids`, `app-server-project-id-by-legacy-project-id-by-host`) from `.codex-global-state.json` (frozen 2026-11-29 on this machine) into `.codex-global-state.sqlite` (`scope='global'`). `state_5.sqlite` also added `thread_source` (`guardian_review`, `subagent`) and `attached_thread_parent_id`. `quota.py` assumed `rateLimits` was always present and `resetsAt` was non-null.
- **OpenCode confirmed defects:** `OpenCodeLimitWatcher` checked only the latest chunk instead of `self._buf` after `native_retry` (dropping split stopped-limit banners) and missed `quota exceeded`/`quota exhausted` banners. `wrapper.py` did not reject new OpenCode v2.0.27 non-interactive subcommands (`auth`, `mcp`, `models`, `stats`, `session`, `service`, `upgrade`, `update`, `debug`, `plugin`, `pair`, `reload`, `uninstall`), and `projects.py` did not load non-archived existing project worktrees from `opencode.db`.
- **Gemini / Antigravity copy defects:** `google_ai.py` did not reject Gemini CLI non-interactive management subcommands (`mcp`, `extensions`, `hooks`, `skills`, `help`), and `limitation("antigravity")` still stated that native Goal actions were unavailable.
- **Fixes implemented:** All confirmed defects above were fixed with regression tests while preserving intentional provider boundaries.

## Remaining limitations and honest boundaries

- **OpenCode shared quota and dashboard sessions:** OpenCode v2.0.27 delegates to whichever model provider the user configures inside OpenCode and has no single shared account quota. At the time of that audit Recharge kept OpenCode in `TERMINAL_PROVIDERS` (no fabricated quota or automatic dashboard recovery) while surfacing saved `opencode.db` projects for `+ New chat`. This was superseded on 2026-12-10: dashboard session discovery, headless delivery, follow-ups and quota-stopped-chat recovery were implemented without inventing shared quota; see [2026-12-10_opencode-v2-sessions.md](2026-12-10_opencode-v2-sessions.md).
- **Claude Desktop OAuth storage:** When `~/.claude/.credentials.json` is empty (`{}`) and `CLAUDE_CODE_OAUTH_TOKEN` is unset, Claude Code's subscription token is not readable from disk and Recharge reports an actionable login error instead of guessing availability.
- **Unfocused desktop composers and ACP vs running Desktop:** For Antigravity Desktop window sends, if focus is outside the composer or a modal dialog blocks submission, Recharge now detects the missing SQLite confirmation and reports a red `uncertain` error rather than green success. For headless `agy acp` sends while Antigravity Desktop is open on another tab, interactive permission prompts that Antigravity still raises outside the user's configured preset continue to be declined (`reject_once`) so Recharge never escalates privileges.
- **Gemini CLI:** Local live testing was not performed because the `gemini` executable is not installed on this machine; changes were verified against documented CLI behavior and unit tests.

## Related documentation

- [Unified provider discovery and recovery](../architecture/2026-11-07_unified-provider-chats.md)
- [Antigravity and `agy` verification notes](2026-12-05_antigravity-and-agy-verification.md)
