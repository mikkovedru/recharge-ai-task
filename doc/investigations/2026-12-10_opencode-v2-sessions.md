# OpenCode V2 session discovery and headless delivery

Date: 2026-12-10. Environment: OpenCode `v2.0.27` (`~/.opencode/bin/opencode`), Linux Mint, live `~/.local/share/opencode/opencode.db`. Supersedes the terminal-only limitation recorded in [2026-12-07_provider-audit-and-fixes.md](2026-12-07_provider-audit-and-fixes.md) §4; that document's earlier findings remain historical.

## Problem

OpenCode showed no chats and incomplete project names in the dashboard, and no dashboard delivery existed at all. OpenCode was classified as a wrapped-terminal-only provider, so its sessions were never read.

## Confirmed findings

- V2 stores everything in SQLite `opencode.db`: `session_v2` (id, project_id, parent_id, slug, directory, title, millisecond `time_created`/`time_updated`/`time_idle`, `idle_outcome`, `time_archived`), `project` (id, worktree, name), `project_directory`/`worktree` (extra roots), and `session_message` (per-turn records; user turns carry `{"text": ...}`, finished turns carry an `idle` record with `outcome` and, on failure, `error.type` such as `provider.quota`).
- On the reference machine every `project.name` was `NULL`, so names must fall back to the worktree basename, then the session directory basename. One session's directory (`obsbot-universal`) also differed from its stored project worktree (`obsbot-camera-control`); session-derived projects must be surfaced too.
- Most sessions are child/subagent sessions (`parent_id` set). Only top-level, non-archived sessions are dashboard chats: the same rule Claude/Muse discovery uses.
- `opencode run --session <id> --format json <message>` continues an exact session headlessly against the background service. A custom session ID creates the session. The user turn is persisted before the model reply, so a provider quota failure (`{"type":"error","error":{"type":"provider.quota","message":"Free usage limit reached..."}}`, exit 1, no "try again" time) still records the message in the chat.
- `opencode run` locates the project from the `PWD` environment variable when attaching to the background service, not from the process cwd alone. Child processes must set `PWD` to the chat directory; otherwise the run lands in whatever project the parent shell was in. Verified live: without `PWD` a new chat was created in the wrong project; with it, in the correct one.
- Piping stdin into `opencode run` appends the stdin text to the message. Delivery must use `stdin=DEVNULL`.
- A single multi-word message argument is persisted with surrounding double quotes (upstream joining behaviour). Passing the message as several words avoids the quotes but destroys newlines/formatting, so Recharge keeps one faithful argument and accepts the cosmetic quotes.
- `opencode session list [--format json]` lists only the current project's top-level sessions; the database is the complete source across projects.
- There is no single shared OpenCode quota: limits belong to the model provider configured inside OpenCode. Session cost/token counts do not establish remaining allowance (requirement G3 stays unimplemented).

## Implemented behaviour

- Discovery (`session_catalog._read_opencode_sessions`): V2 `session_v2`, V1 database `session` table, and legacy V1 JSON files (`storage/session/<project>/*.json`) fallbacks. Titles fall back to the first user message, then the slug. Task status is `Running` for recently active sessions without an idle record, `Error` when the last turn failed, otherwise `Saved`.
- Projects (`projects.load_projects`): stored projects with extra roots from `project_directory`/`worktree`, plus session-derived directories, named from the stored project name or basenames. A double-prefix bug in generated project IDs (`opencode:opencode:<path>`) was fixed.
- Delivery (`session_delivery._continue_opencode`): `opencode run --session <id> --format json` with the user-turn count in `session_message` compared before/after. Exit 0 plus a recorded user turn is acceptance; a recorded turn with a provider error is a named failure, not a silent retry; a timeout after recording is `DeliveryUncertain`. Busy detection reads process command lines for an explicit `--session` and refuses to duplicate a chat owned by a live terminal in the same directory.
- New chats (`new_chat._create_opencode`): headless creation with a generated session ID retained through the allocation callback before the run, mirroring Antigravity creation.
- Monitoring (`watch._run_opencode_watch`): no quota polling. Automatic signals resume only sessions whose last finished turn ended with a quota/rate-limit error (`opencode.session_limit_state`), after the grace period; follow-ups dispatch when idle; queued new chats start after grace. Manual **Send now** is never quota-gated.
- OpenCode left `TERMINAL_PROVIDERS`; wrapped terminals (`run --provider opencode`) keep working with broader reset phrasings (`resets at`, `retry after`, `available again at`). Limit banners without an explicit reset time (for example OpenCode's free-usage message) deliberately schedule nothing.

## Remaining limitations

- No shared quota percentages or quota-based wake times for dashboard chats (G3). The model provider's own limits apply inside OpenCode.
- Native OpenCode Goals do not exist; Goal actions and queued goal follow-ups stay unavailable, while queued message follow-ups work.
- Server-API delivery (requirement G4) was not used; the supported CLI `run --session` path is used instead. Remote/attached servers are out of scope.
- GUI click tests for the full dashboard could not run in the development environment (no `openbox`); the non-click OpenCode UI test passes under Xvfb.

## Correction: API delivery (2026-12-10, user-reported)

The CLI-first delivery above had two defects reported from real use: the persisted message was wrapped in double quotes, and confirmation took minutes because `opencode run` was awaited until the whole model turn finished (one observed freeze lasted 184 seconds while the UI appeared stuck).

Delivery and creation now prefer the V2 session API (`opencode api post /api/session/{id}/prompt` with `{"text": ...}`): the exact text is persisted (verified live, newlines intact), and admission is confirmed immediately by the admitted message ID plus a database check. Creation uses `POST /api/session` with an explicit `location.directory`. The `opencode run` path remains only as a fallback for builds without the API (snapshot taken before spawn: the original code took the snapshot after spawning, racing the recording). The 2026-12-11 review additionally confines prompt words after `--` and rejects whitespace the fallback cannot preserve; it no longer silently normalizes multiline messages. Acceptance windows for other providers are unchanged.

See the [1.2 provider review](2026-12-11_provider-review-before-1.2.md) for subsequent corrections to claim ownership, busy-state detection, legacy identity validation, project IDs and monitored-delivery policies.
