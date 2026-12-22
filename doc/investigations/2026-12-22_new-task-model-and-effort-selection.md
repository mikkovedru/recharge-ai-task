# New-chat model and effort selection

Date: 2026-12-22. Scope: optional AI model and reasoning/thinking effort (or variant) selection for **New chat…** across all six providers (`codex`, `claude`, `muse`, `antigravity`, `gemini`, `opencode`).

## Problem and scope

Before this change, Recharge created new chats using each provider's default model and effort settings. Users could not choose a specific model or reasoning/thinking level when queuing a new chat. This investigation records the verified CLI and protocol contracts, implemented behavior, design tradeoffs, and provider limitations.

## Verified environment (2026-12-22)

- Locally inspected binaries and schemas on Linux:
  - `codex-cli 0.179.0`: `--help`, `app-server generate-json-schema`, and live `model/list`.
  - `claude 2.1.353`: `--help`.
  - `muse 1.5.1 (1.5.1-R11278.1)`: `--help`, `exec --help`, and `exec --list-models` with `MUSE_NO_AUTO_UPDATE=1`.
  - `agy 1.6.2`: `--help`, `models --help`, `acp --help`, and live `agy models`.
  - `opencode v2.0.27`: `--help`, `run --help`, `models --help`, live `opencode models`, and live `opencode api get /openapi.json`.
- Not installed locally: `gemini` (Google Gemini CLI). All Gemini CLI model and effort behavior is based on upstream documentation and verified via mocked/fixture tests only.

The binary and schema inspection above records what the installed CLIs advertise and return during discovery. It does not claim that paid model turns were executed for every model and effort combination.

## Provider capability and contract matrix

| Provider | Model delivery mechanism | Effort / variant mechanism | Supported effort scale | Model discovery method | Verification status |
|---|---|---|---|---|---|
| `codex` | `thread/start` `params.model` (also `terminal_command`: `--model <model>`) | `thread/start` `params.config = {"model_reasoning_effort": <effort>}` (also `terminal_command`: `-c model_reasoning_effort=<effort>`) | Per-model values from `model/list` `supportedReasoningEfforts`; fallback list: `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent`; custom tokens allowed | Live: short-lived `CreationServer` (`codex app-server` `model/list`) | Schema and live `model/list` inspected (`codex-cli 0.179.0`); execution unit-tested with fakes |
| `claude` | Interactive terminal: `--model <model>` | Interactive terminal: `--effort <level>` | Fixed: `low`, `medium`, `high`, `xhigh`, `max` | Static documented aliases (`opus`, `sonnet`, `haiku`, `fable`, `best`); manual full ID entry | CLI `--help` inspected (`claude 2.1.353`); no live listing command; unit-tested with fakes |
| `muse` | Interactive terminal: `--model <model>` | Interactive terminal: `--reasoning-effort <level>` | Fixed: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra` | Live: `muse exec --list-models` with `MUSE_NO_AUTO_UPDATE=1` (requires sign-in) | CLI `--help`, `exec --help`, `exec --list-models` inspected (`muse 1.5.1`); unit-tested with fakes |
| `antigravity` | Headless `stream-json` and interactive terminal: `--model <model>` | Headless `stream-json` and interactive terminal: `--effort <level>` | Fixed: `none`, `low`, `medium`, `high`, `xhigh`, `max` | Live: `agy models` with `ANTIGRAVITY_CLI_HOME` (tab-separated `<id>\t<label>`) | CLI `--help`, `models --help`, `acp --help`, live `agy models` inspected (`agy 1.6.2`); unit-tested with fakes |
| `gemini` | Headless `gemini --output-format stream-json -p` and interactive terminal: `--model <model>` | None via CLI; configure `thinkingConfig` under `modelConfigs.customAliases` in Gemini's `settings.json` and pass that alias as `--model` | Disabled (`effort_supported=False`); non-empty effort rejected | Static documented aliases (`auto`, `pro`, `flash`, `flash-lite`); manual custom alias entry | Not installed locally; upstream docs and fixture/mocked tests only |
| `opencode` | V2 API `POST /api/session` `model: {"providerID", "id"}`; fallback `opencode run --model provider/model` | V2 API `model.variant`; fallback `opencode run --model provider/model#variant` (requires `provider/model`) | Editable provider-defined variant (no fixed scale); dropdown suggestions: `low`, `medium`, `high`, `xhigh`, `max` | Live: `opencode models` (`provider/model` IDs only; no variant list) | CLI `--help`, `run --help`, `models --help`, live `opencode models`, live `/openapi.json` inspected (`opencode v2.0.27`); unit-tested with fakes |

## Confirmed limitations by provider

### OpenAI Codex

- `v2/ThreadStartParams` accepts `model` and `config` (`{"model_reasoning_effort": <effort>}`), not a top-level `reasoningEffort` field.
- First-turn delivery uses Codex desktop IPC (`thread-follower-start-turn` with `"context": {"inheritThreadSettings": True}` in `recharge_ai_task/codex_ipc.py`) or `recharge_ai_task/desktop_tools.py` (`send_message_to_thread`, which sends `threadId`, `hostId`, and `prompt` with no model or effort override). Desktop overrides or unsupported model/effort combinations can cause Codex to fall back or reject the turn.
- Subsequent turns inherit thread settings.
- Live model discovery spawns a short-lived `CreationServer` to call `model/list`, filters out entries with `hidden: true`, sorts `isDefault: true` entries first, and reads `supportedReasoningEfforts` (`reasoningEffort`) and `defaultReasoningEffort`.
- `PROVIDER_MODEL_SPECS["codex"]` leaves `allowed_efforts` empty so live per-model efforts and custom tokens pass validation; when a model omits `supportedReasoningEfforts`, the dialog offers `default_efforts` (`low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent`).

### Anthropic Claude Code

- Claude Code provides no CLI command to list available models. Recharge returns a `"static"` catalog of documented aliases (`opus`, `sonnet`, `haiku`, `fable`, `best`) without spawning a subprocess, and users can type any full model ID manually.
- Effort passes `--effort <level>` using the fixed set `low`, `medium`, `high`, `xhigh`, `max`. Actual effort support depends on the selected Claude model.
- New chats launch an interactive terminal via `recharge_ai_task/new_chat.py` (`terminal_command` and `start_chat`) and remain in the unconfirmed `launched` phase because launching a terminal does not prove prompt acceptance.

### Meta Muse Code

- Passes `--model <model>` and `--reasoning-effort <level>` (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`) with `MUSE_NO_AUTO_UPDATE=1` set for both discovery (`_discover_muse_models`) and terminal launches (`start_chat`).
- `muse exec --list-models` requires Muse authentication (`muse login` or `META_API_KEY`). When unauthenticated or failing, discovery returns `source="unavailable"` with a sign-in hint without forwarding arbitrary subprocess output or credentials; users can leave the model at default or type a model ID manually.
- Effort support depends on the underlying Muse provider and model.
- New chats launch an interactive terminal and remain in the unconfirmed `launched` phase.

### Google Antigravity (`agy`)

- Passes `--model <model>` and `--effort <level>` (`none`, `low`, `medium`, `high`, `xhigh`, `max`) in both headless `stream-json` creation (`_create_antigravity`) and interactive terminal launches (`terminal_command`).
- Many `agy` model IDs already encode an effort or thinking tier (for example `gemini-helium-xhigh` or `claude-opus-5-5-high`). Recharge forwards `--effort` alongside `--model`; effective precedence depends on `agy` and the selected model and was not verified against paid turns for every pair.
- `agy models` queries the language server with `ANTIGRAVITY_CLI_HOME` set to `antigravity_cli_home().resolve()`. It requires sign-in, can take several seconds, and outputs tab-separated `<id>\t<label>` lines; lines without a tab or with invalid tokens are ignored.
- `agy acp` does not accept `--model` or `--effort`.
- Antigravity tracks separate quota pools (`Gemini` vs `Claude/GPT`) that can exhaust independently.

### Google Gemini CLI

- Passes `--model <model>` only, in both headless creation (`_create_gemini`) and interactive terminal launches (`terminal_command`).
- Gemini CLI has no standalone CLI flag for effort or thinking level. According to upstream documentation, thinking configuration is only available via `modelConfigs.customAliases` (`thinkingConfig.thinkingLevel` or `thinkingConfig.thinkingBudget`) in Gemini's `settings.json`, then selected by passing that alias to `--model`.
- Recharge intentionally does not edit `~/.gemini/settings.json`. In `NewChatDialog`, the effort control shows `"Not supported by Gemini CLI"` and is disabled; `validate_model_and_effort()` rejects any non-empty effort value for `gemini`.
- Discovery returns a `"static"` catalog of documented aliases (`auto`, `pro`, `flash`, `flash-lite`) without spawning a subprocess. Users can enter a custom `modelConfigs` alias manually.
- Because `gemini` is not installed locally, all Gemini CLI behavior is unverified against a live binary and covered by fixture/mocked tests only.

### OpenCode

- OpenCode uses provider-defined model variants rather than a universal effort scale.
- Both V2 API `POST /api/session` (`Model.Ref` requires `providerID` and `id`, has `additionalProperties: false`, and accepts optional `variant` matching `^[^#]+$`) and the fallback CLI `opencode run --model provider/model#variant` require a `provider/model` ID whenever a variant is set. Setting a variant without a model is rejected, and `NewChatDialog` disables the editable variant box until a model is entered or a variant is already present.
- `parse_opencode_model()` accepts `provider/model` plus an optional variant either after `#` in **Model** or in **Effort / variant**, but rejects specifying both, rejects `#` inside **Effort / variant**, and rejects missing `provider/` or `/model`. `validate_model_and_effort()` normalizes both forms to `(provider/model, variant)`.
- `POST /api/session/{sessionID}/prompt` does not accept a `model` field; model and variant are sent only during `POST /api/session`.
- `opencode models` lists `provider/model` IDs but does not enumerate per-model variants. The dialog offers `low`, `medium`, `high`, `xhigh`, `max` as editable convenience suggestions only.
- The top-level interactive `opencode` CLI does not accept `--model`; `terminal_command()` omits model and effort flags for OpenCode. Recharge creates OpenCode new chats through the V2 API or the `opencode run` fallback.

### Cross-provider input, UI, and queue limitations

- Token validation (`_clean_token()` in `recharge_ai_task/model_options.py`) rejects non-text values, NUL characters, ASCII control characters/newlines, internal whitespace, and values starting with `-` to prevent malformed arguments or CLI flag injection.
- Saved `model` and `effort` choices on a queued `new_chat` target are displayed read-only in **Targets & actions** (on the `New chat` badge tooltip, the row tooltip, and the `new_chat_settings` label in the detail panel). They cannot be edited in place after queuing; to change them, remove the queued task and create a new one.
- Model and effort selection applies only to new-chat creation. Recharge does not send per-turn model or effort overrides when continuing already-existing chats.
- Per-provider model and effort selections stay in memory inside `NewChatDialog` while switching providers (`_provider_model_state`), and async model-catalog refreshes run on background threads guarded by a generation counter (`_model_load_gen`). Selecting a provider default stores empty strings so the provider chooses its own default.

## Design decisions and rejected alternatives

- **Do not mutate Gemini `settings.json`:** Writing `modelConfigs.customAliases` into `~/.gemini/settings.json` would modify global user configuration outside Recharge's config directory and risk colliding with user-managed settings. Disabling effort and explaining the custom-alias workflow keeps user configuration untouched and avoids silent no-ops.
- **Pass Codex model and effort at `thread/start` instead of modifying desktop IPC/tools:** Both `thread-follower-start-turn` (which sends `inheritThreadSettings: True`) and `send_message_to_thread` (which accepts only `threadId`, `hostId`, and `prompt`) intentionally omit model/effort overrides. Supplying `model` and `config.model_reasoning_effort` when creating the thread preserves existing delivery contracts for both new and existing chats.
- **Use `NewChatRequest.from_dict()` for deserialization:** Older queued `new_chat` records saved in `config.json` lack `model` and `effort` keys. `NewChatRequest.from_dict()` filters to known dataclass fields so missing keys default to `""` and unknown keys are ignored without requiring a destructive migration.

## Relevant files and cross-links

- Implementation: [model_options.py](../../recharge_ai_task/model_options.py), [new_chat.py](../../recharge_ai_task/new_chat.py), [new_chat_ui.py](../../recharge_ai_task/new_chat_ui.py), [recipient_ui.py](../../recharge_ai_task/recipient_ui.py), [queued_chats.py](../../recharge_ai_task/queued_chats.py), [codex_ipc.py](../../recharge_ai_task/codex_ipc.py), [desktop_tools.py](../../recharge_ai_task/desktop_tools.py).
- Tests: [test_model_options.py](../../tests/test_model_options.py), [test_new_chat.py](../../tests/test_new_chat.py), [test_new_chat_ui.py](../../tests/test_new_chat_ui.py), [test_queued_chats.py](../../tests/test_queued_chats.py), [test_recipient_ui.py](../../tests/test_recipient_ui.py).
- Related documentation: [New chat creation architecture](../architecture/2026-12-01_new-chat-creation.md), [OpenCode V2 sessions](2026-12-10_opencode-v2-sessions.md), [Gemini dashboard promotion and Muse audit](2026-12-10_gemini-and-muse-dashboard.md).
