# Gemini dashboard promotion and Muse 1.4.28 audit

Date: 2026-12-10. Companion to [2026-12-10_opencode-v2-sessions.md](2026-12-10_opencode-v2-sessions.md), which now also records the OpenCode API-delivery correction (exact text, prompt admission confirmation instead of waiting out the turn).

## Muse audit (was it terminal-only?)

No. Muse was already a dashboard provider (discovery, quota tab, watch, follow-ups). Live verification against the installed `Muse Code 1.4.28` found:

- Discovery works: a session created with `muse exec --provider echo --json --session-id <uuid>` appeared with its real title, project name, and directory, and validated.
- Delivery works: `continue_session` returned acceptance for a second prompt once the test shim stopped doubling the `exec` subcommand (a shim artefact, not a product bug: the first failure was the shim injecting the word `exec` into the prompt).
- `muse usage --json` reports "not logged in" on this machine; Recharge correctly surfaces an actionable error and assumes no recovery.
- Defects fixed: projects only appeared after a chat was already selected: they are now derived from Muse's own session discovery; `muse attach <session-ref>` processes were not recognised as chat owners, which could have allowed a duplicate headless continuation while a terminal was attached.

Remaining limits: consumer Muse app/browser chats still have no bridge; subscription quota parsing is fixture-verified (this machine is not logged in); the session-protocol terminal behind `attach` is off by default upstream.

## Gemini: terminal-only, now promoted

Gemini CLI was the last `TERMINAL_PROVIDERS` member. It is now a full dashboard provider with the same honest boundary as OpenCode: no shared quota is invented, and automatic monitoring resumes only quota/rate-limit-stopped sessions.

Confirmed storage and CLI facts (upstream docs and `google-gemini/gemini-cli` sources, cross-checked 2026-12-10; the reference machine has no `gemini` executable installed, so Gemini verification is fixture-based):

- Sessions live in `~/.gemini/tmp/<project>/chats/` (`GEMINI_CLI_HOME` moves the tree). Newer builds name the project directory with a slug from `projects.json` (`{absolute_path: slug}`) plus a `.project_root` marker file containing the absolute path; older builds used the SHA-256 of the project path, and migrated copies can exist in both forms. Discovery resolves paths from markers first, then the registry, then a hash match, and deduplicates sessions present in both forms.
- JSONL files start with a metadata record (`sessionId`, `projectHash`, `startTime`, `lastUpdated`, `kind`), followed by message records (`type: user|gemini|info|error|warning`, ISO timestamps, string-or-parts content). Legacy single-object `.json` records are also read. Subagent transcripts (nested directories, `kind: "subagent"`) are skipped.
- Titles come from the metadata `summary` when present, else the first user message: Gemini has no user-set session titles.
- Headless continuation is `gemini --resume <uuid> --output-format stream-json -p <message>`. Stream-json events are `init` (with `session_id`), `message` (role user/assistant), `tool_use`, `tool_result`, `error` (with `severity`), and `result` (with `status`). Acceptance is the streamed user-message event plus a persisted user record; the turn keeps running in the background under the claim lock, so confirmation is prompt while slow providers elsewhere retain their full acceptance windows. `--resume` with a bare value means "latest in this directory" and is treated as an unknown owner by the busy check.
- New chats are created with `gemini -p <message> --output-format stream-json`; the session ID comes from the init event and is retained through the allocation callback immediately.
- Quota-stopped detection reads the last recorded turn: an `error` record whose text mentions quota/rate-limit/429/resource-exhausted marks the session for automatic resume after grace.

## Limits

- No live Gemini verification was possible on the reference machine (CLI not installed); storage parsing, delivery, creation, follow-ups, and monitoring are covered by fixture/fake-binary regression tests built from the upstream formats above.
- Gemini sessions whose project directory cannot be resolved from markers, the registry, or a hash match are listed with their slug as the project name and an empty working directory; delivery is then blocked honestly until the project can be identified.
- No native Goals for Gemini or OpenCode; queued goal follow-ups are rejected explicitly.

## Subsequent review

The [1.2 provider review](2026-12-11_provider-review-before-1.2.md) corrects the `GEMINI_CLI_HOME` home-root contract, JSONL metadata and legacy quota-state parsing, acceptance verification and named Muse attach ownership. It also documents shared monitor safety rules and the remaining bounded-parser limitations.
