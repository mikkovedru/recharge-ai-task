# Quota Ping Signals Architecture

Date: 2026-12-23

## Problem and design goal

Several AI subscription providers only start their rolling 5-hour or 7-day weekly quota reset timers after receiving the first message in a new window. When a window remains unstarted (`resets_at == 0` with `used_percent == 0`), the next reset shifts later and reduces usable weekly capacity. Quota pings send a minimal, isolated, headless message through each provider's native CLI so the provider starts its quota timer automatically or on a user-chosen schedule without polluting active chats or project folders.

## Architecture overview

The feature is separated into three layers that mirror existing Recharge subsystems (`queued_chats.py`, `followup_queue.py`, `new_chat_ui.py`, `recipient_ui.py`):

1. **Configuration store and scheduling engine** ([pings.py](../../recharge_ai_task/pings.py)): defines `PingConfig`, SQLite WAL storage at `config_dir() / "pings.sqlite"` (`PingStore`), 8 curated accessible light/dark color presets with WCAG foreground contrast selection (`contrast_foreground`), quota-window matching (`select_quota_window`, including Antigravity `Gemini` and `Claude/GPT` groups), and deterministic scheduling (`evaluate_ping`).
2. **Minimal-cost delivery and background scheduler** ([ping_delivery.py](../../recharge_ai_task/ping_delivery.py), [tray.py](../../recharge_ai_task/tray.py), [tray_control.py](../../recharge_ai_task/tray_control.py), [activity.py](../../recharge_ai_task/activity.py)): executes low-cost native CLI commands inside `config_dir() / "ping-sandbox"`, verifies whether the quota timer started when supported, records `ActivityLog` events (`action="ping"`), and runs `PingScheduler` as a dedicated daemon thread in `TrayApp` independent of chat-recovery `monitoring_enabled`.
3. **Dashboard UI** ([ping_ui.py](../../recharge_ai_task/ping_ui.py), [target_ui.py](../../recharge_ai_task/target_ui.py), [recipient_ui.py](../../recharge_ai_task/recipient_ui.py)): adds the `New ping…` button (`Ctrl+P`) directly next to `New chat…`, provides `PingDialog` for creating and editing pings, and renders configured pings inside a visually distinct `Quota pings` group beneath `Chats & targets` in `Targets & actions`.

## Per-provider ping delivery strategies

In line with [Provider API use and alternatives](../investigations/2026-12-11_provider-api-usage-and-alternatives.md), pings never introduce direct private inference HTTP clients or credential extraction; every provider uses its native headless CLI in `config_dir() / "ping-sandbox"` with default prompt `"Reply with only: ok"`.

| Provider | Primary minimal headless command | Fallback on unrecognized flag | Quota-timer verification |
| --- | --- | --- | --- |
| Codex (`codex`) | `codex exec --ephemeral --skip-git-repo-check --sandbox read-only [-m MODEL] [-c model_reasoning_effort="low"] <msg>` (`CODEX_HOME` if profile set) | Same without `--ephemeral` | Yes (`fetch_quota`) |
| Claude (`claude`) | `claude --print --output-format json --no-session-persistence --max-turns 1 --tools "" [--model MODEL] [--effort low] <msg>` (`CLAUDE_CONFIG_DIR` if profile set) | `claude --print --output-format json --max-turns 1 [--model MODEL] <msg>` | Yes (`fetch_claude_quota`) |
| Meta Muse Code (`muse`) | `muse exec --json --preset empty --no-session-log --max-model-steps 1 --max-tool-output-bytes 0 --disable-web-tools --disable-reminders --disable-request-user-input --no-foreign-personal-context --approval-mode never --approval-judge off --no-parallel-tool-calls --reasoning-effort none [--model MODEL] <msg>` (`MUSE_NO_AUTO_UPDATE=1`) | `muse exec --json [--model MODEL] <msg>` | Yes (`fetch_muse_quota`) |
| Google Antigravity (`antigravity`) | `agy --output-format stream-json --disable-slash-commands --effort low [--model MODEL] --print=<msg>` | `agy --output-format stream-json [--model MODEL] --print=<msg>` | Yes (`fetch_antigravity_quota`, supports `Gemini` and `Claude/GPT` groups) |
| Google Gemini CLI (`gemini`) | `gemini --output-format stream-json [--model MODEL] -p <msg>` | None | No shared quota API (interval fallback) |
| OpenCode (`opencode`) | `opencode run --format json [--model MODEL] <msg>` | None | No shared quota API (interval fallback) |

## Scheduling modes and safeguards

- **Automatic weekly (`auto_weekly`):** For quota-tracked providers, inspects the matching weekly window (`window_duration_mins >= 1440`). Fires when unstarted (`resets_at == 0` and `used_percent == 0`) or after `resets_at + delay_seconds`. When active (`resets_at > now`), schedules `resets_at + delay_seconds` without redundant pings. Falls back to a 7-day interval for providers without a shared quota API (`gemini`, `opencode`).
- **Automatic 5h (`auto_5h`):** Same quota-aware behavior targeting the 5-hour window (`0 < window_duration_mins <= 600`), with an optional active-hours window (for example `07:00`–`23:00`) so pings do not wake or shift a 5-hour window overnight. Falls back to a 5-hour interval when no quota API exists.
- **Specific time (`specific_time`):** Supports `weekly` (selected weekdays + `HH:MM`), `daily` (`HH:MM`), and `once` (`YYYY-MM-DD HH:MM`, auto-paused after succeeding). Supports an optional `skip_if_active` guard and a 30-minute missed-run grace window so sleep/wake does not replay stale schedules.
- **Anti-spam and concurrency:** `PingScheduler` serializes execution per provider, enforces a 90-second post-ping cooldown while waiting for provider quota APIs to reflect newly started timers (while still immediately surfacing real active `resets_at` countdowns once reported), applies exponential error backoff (60s up to 900s), and re-checks live quota before firing on an expired cached window.

## UI and target-list grouping decision

Pings are displayed inside `RecipientPanel` (`Targets & actions`) as a separate `Quota pings` `Gtk.ListBox` group (`PingGroupSection`) directly beneath `Chats & targets` (`RecipientPanel.list`) rather than mixing non-`Target` rows into `RecipientPanel.list`. This preserves multi-selection, `TransferButton`, allowance counters, and all existing target-list invariants while making grouping visually explicit and sharing `ProviderButtons` filtering cleanly. Each row provides custom color coding (4px Cairo left stripe + WCAG-contrasting schedule badge + subtle row tint), icon+text status pills, live 1-second countdowns, linked `On` / `Pause` toggles, `Ping now`, `Edit`, and `Delete`.

## Known limitations and verification bounds

- Live authenticated provider ping execution was not run against external AI services during automated tests; command construction, flag fallback, JSON/NDJSON error parsing, quota verification, scheduler timing, and GTK UI workflows are verified with deterministic fakes and isolated X11 GUI tests ([test_pings.py](../../tests/test_pings.py), [test_ping_delivery.py](../../tests/test_ping_delivery.py), [test_ping_ui.py](../../tests/test_ping_ui.py)).
- Meta Muse Code's existing `parse_usage` contract ([muse.py](../../recharge_ai_task/muse.py)) rejects `resetsAtMs == 0` as invalid allowance data (`tests/test_muse.py`); that parser contract was intentionally preserved, so unstarted Muse windows rely on Muse returning a valid snapshot or fall back to interval scheduling when quota parsing fails.
- Antigravity `agy` does not currently advertise a `--no-session-persistence` CLI flag; ping turns may remain in `agy conversations` until cleaned up.
