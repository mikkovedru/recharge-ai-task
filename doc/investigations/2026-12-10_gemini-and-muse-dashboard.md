# Gemini dashboard promotion

Date: 2026-12-10. Companion to [2026-12-10_opencode-v2-sessions.md](2026-12-10_opencode-v2-sessions.md).

## Gemini: terminal-only, now promoted

Gemini CLI was the last `TERMINAL_PROVIDERS` member. It is now a full dashboard provider with the same honest boundary as OpenCode: no shared quota is invented, and automatic monitoring resumes only quota/rate-limit-stopped sessions.

Confirmed storage and CLI facts (upstream docs and `google-gemini/gemini-cli` sources, cross-checked 2026-12-10; the reference machine has no `gemini` executable installed, so Gemini verification is fixture-based):

- Sessions live in `~/.gemini/tmp/<project>/chats/` (`GEMINI_CLI_HOME` moves the tree). Newer builds name the project directory with a slug from `projects.json` (`{absolute_path: slug}`) plus a `.project_root` marker file containing the absolute path; older builds used the SHA-256 of the project path, and migrated copies can exist in both forms. Discovery resolves paths from markers first, then the registry, then a hash match, and deduplicates sessions present in both forms.
- JSONL files start with a metadata record (`sessionId`, `projectHash`, `startTime`, `lastUpdated`, `kind`), followed by message records (`type: user|gemini|info|error|warning`, ISO timestamps, string-or-parts content). Legacy single-object `.json` records are also read. Subagent transcripts (nested directories, `kind: "subagent"`) are skipped.
- Titles come from the metadata `summary` when present, else the first user message — Gemini has no user-set session titles.
- Headless continuation is `gemini --resume <uuid> --output-format stream-json -p <message>`. Stream-json events are `init` (with `session_id`), `message` (role user/assistant), `tool_use`, `tool_result`, `error` (with `severity`), and `result` (with `status`). Acceptance is the streamed user-message event plus a persisted user record; the turn keeps running in the background under the claim lock, so confirmation is prompt while slow providers elsewhere retain their full acceptance windows. `--resume` with a bare value means "latest in this directory" and is treated as an unknown owner by the busy check.
- New chats are created with `gemini -p <message> --output-format stream-json`; the session ID comes from the init event and is retained through the allocation callback immediately.
- Quota-stopped detection reads the last recorded turn: an `error` record whose text mentions quota/rate-limit/429/resource-exhausted marks the session for automatic resume after grace.

## Limits

- No live Gemini verification was possible on the reference machine (CLI not installed); storage parsing, delivery, creation, follow-ups, and monitoring are covered by fixture/fake-binary regression tests built from the upstream formats above.
- Gemini sessions whose project directory cannot be resolved from markers, the registry, or a hash match are listed with their slug as the project name and an empty working directory; delivery is then blocked honestly until the project can be identified.
- No native Goals for Gemini or OpenCode; queued goal follow-ups are rejected explicitly.
