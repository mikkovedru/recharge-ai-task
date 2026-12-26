# Recharge AI-task

**Recharge AI-task** automates handling quota limits and goals/messages of different AI providers. It is a user-friendly program for demanding AI users, made for both GUI mouse-clickers and CLI automation-wizards.

- Supported AI providers:
  1. **OpenAI Codex**
  2. **Claude Code**
  3. **Meta (Facebook) Muse Code**
  4. **Google Antigravity** (GUI and CLI; desktop windows, saved `agy` CLI conversations, quota via `agy usage --json`, and wrapped `agy` terminals)
  5. **Google Gemini CLI:** local chats discovered in the dashboard, continued headlessly, plus wrapped interactive terminals
  6. **OpenCode** (Qwen, DeepSeek, and other configured models): local chats discovered in the dashboard, continued headlessly, plus wrapped interactive terminals.
  
- **Linux** (dashboard, a system tray, and CLI terminal commands) and **Windows** (tray, CLI).
- User-friendly. Power-user-friendly. Polished.
- Portable exec, `.deb`, `.AppImage` (incl `.zsync` delta files for updates), `.flatpak`, Windows `.exe`.

![Recharge AI-task main screen](docs/assets/2026-11-17_Screenshot_Recharge-AI-task_Main-screen.png)

The Linux dashboard brings the whole functionality under one roof.

- send goal continuation signals, messages or both
- existing chats or create new chats
- global messages and custom messages (send always or only once)
- various options to limit the amount of sent signals
- queue sending different messages one after another in the same chat
- activity log, colored error messages, polished and understandable interface

## Legalities

This is a legal automation utility tool. The program uses the abilities that are provided by AI-providers. The program works within the official rules and confinements.

**We are not circumventing quota restrictions, breaking any functionality nor improperly accessing infrastructure in the way it was not designed and meant to. The intended purpose is workflow continuity rather than circumventing access restrictions.**

We are simply making the use of AI providers easier, better and more efficient. Maximizing subscription quota withing a permitted allowance is absolutely legal.

### An Anthropic example

Anthropic has an official documentation page titled [Run Claude Code programmatically](https://code.claude.com/docs/en/headless). It documents functionality for scripting, CI/CD, unattended execution, resuming conversations, structured output and integration into build scripts.

For example:

```
claude -p "Continue working on the task"
```

This is not an unofficial exploit. It is functionality deliberately provided and documented by Anthropic.

Recharge AI-task is not a harness (may or may not be legal). It doesn't use modified Claude Code binary. We are not a hosted AI service that resells Claude access, with Recharge you use your local, bring-your-own-installation architecture.

Its [Legal and compliance documentation](https://code.claude.com/docs/en/legal-and-compliance) says that restrictions on third-party credential use do not prevent an end user from signing in to an:

> unmodified Claude Code binary with their own Claude subscription

Anthropic also explicitly recognizes ordinary individual use of Claude Code and the Agent SDK in its subscription usage assumptions.

## Use scenarios

Continue selected AI tasks (by resuming goals and sending custom messages) after their quota usage limits are reset.

- Is your development velocity consistently limited by AI providers' 5h/weekly quota limits?
- Is your psychological velocity on the negative slop as well? Are you tired of fighting against this limit, running to your computer at specific time (even setting an alarm and purposefully waking up) just to restart a long-running task?
- Do you have resets expiring soon and you want to push the current quota limits to their limited limits?

Automatically reset tasks according to your token quota limits.

- Do you have a specific work plan and want to send goal continuation signals and custom messages to different tasks?
- Do you want to limit how much those signals are being sent, so you have some tokens left for the rest of the week?
- Do you want to do all that across different AI providers?

Better handle your goals and messages.

- Do you want for several separate tasks to be done in the same chat (next one after the previous one is completed), to improve work (same context) and to save due to better usage of cache?
- Limit work individually, chat by chat.

## Goals vs. messages

**TLDR: Goal is sent first. Message is sent after a delay, no matter how Goal sending went.**

Choose **Send message**, **Resume goal**, or both. Hover over the info icon beside **Message status** for sending guidance or beside **Goal status** for recovery rules.

![Recharge AI-task task status hover info](docs/assets/2026-11-23_Screenshot_Task-status-example.png)

If both Goal and Message type are selected, the algorithm is:

1. First the Goal continuation signal is sent.
2. It will be attempted for a few minutes.
3. After success, failure, time-out or uncertainty, the Message signal is sent.

## Download and start

Get the files from [GitHub Releases](https://github.com/mikkovedru/recharge-ai-task/releases). Python is bundled; install and sign in to the AI provider you intend to use separately.

| Platform | Download | Start |
|---|---|---|
| Linux x86_64 (Debian with glibc 2.39+ / Ubuntu 24.04 / Mint 22 family) | Linux ZIP or raw `recharge-ai-task` | Extract if needed, allow execution, then open `recharge-ai-task` |
| Debian / Ubuntu / Mint x86_64 (glibc 2.39+) | `recharge-ai-task_1.2_amd64.deb` | Install with `sudo apt install ./recharge-ai-task_1.2_amd64.deb`, then open from the app menu |
| Linux x86_64 AppImage (glibc 2.39+) | `recharge-ai-task-1.2-x86_64.AppImage`; `.AppImage.zsync` for updates | Allow execution, then open the AppImage; see [installation and updates](#appimage-installation-and-updates) |
| Linux x86_64 Flatpak (host glibc 2.39+) | `recharge-ai-task-1.2-x86_64.flatpak` | Install the standalone file, then launch from the app menu |
| Windows x86_64 | `recharge-ai-task-1.2-windows-x86_64.zip` | Extract both executables together and open `recharge-ai-task.exe` for the tray |

### Linux vs. Windows

Linux has **one executable** for the dashboard, tray and terminal commands. The portable app registers a per-user menu entry and file icon when opened; keep the executable at a permanent location. You can refresh integration with `./recharge-ai-task --install-desktop`. No installer script is needed. Closing the dashboard leaves the tray running; use **Quit Recharge** below Settings or **Exit** in the tray to quit completely. `./recharge-ai-task --tray` starts without opening the dashboard.

Windows currently provides a **tray and terminal interface**, without the Linux graphical dashboard. Keep `recharge-ai-task-cli.exe` beside the tray executable for terminal actions and configuration. The ZIP includes both executables, usage/build documentation and the license. See the [Windows portable guide](docs/2026-11-17_windows-portable.md) for downloads, PowerShell commands and checksum verification. Native verification is tracked in the [release guide](RELEASE.md).

### For a portable Linux download

```bash
chmod +x recharge-ai-task
./recharge-ai-task
```

### The Linux Debian/Ubuntu/Mint Cinnamon package

#### Install

Download the latest **.deb** package, run it and install it.

#### Remove

Use Cinnamon’s **Uninstall** action or Synaptic to remove the installed package. You can also run `recharge-ai-task --uninstall` to open the Recharge removal dialog with its logo and GitHub link; it opens a terminal where apt requests your password and confirmation. The launcher also includes an **Uninstall Recharge AI-task…** action. Your personal settings and logs are retained. Captain’s downloaded `.deb` window offers reinstall only; its buttons are controlled by the system installer. Captain also changes the short description to title case (rendering `AI` as `Ai`) and does not display the package logo or GitHub Homepage link. The stored description preserves `AI` correctly. The Recharge removal dialog and supporting software managers show the logo and GitHub link; opening the `.deb` in Captain does not.

#### Update

No need to remove the old package. Simply download the latest **.deb** package, run it and install it on top of the old one.

After updating from an older build, launch `/usr/bin/recharge-ai-task` once. It removes the older generated per-user launcher that could hide the package-owned menu entry and prevent Cinnamon from finding the package. Customized user launchers are preserved and reported for manual review.

### AppImage installation and updates

AppImage format is really cool. Download an application, make it executable, and run! No need to install. No system libraries or system preferences are altered. No need to fight dependencies, everything needed is in one nifty file, running on all common Linux distributions.

```bash
chmod +x recharge-ai-task-1.2-x86_64.AppImage
./recharge-ai-task-1.2-x86_64.AppImage
```

If FUSE mounting is unavailable, use `./recharge-ai-task-1.2-x86_64.AppImage --appimage-extract-and-run`. Verify the download with `sha256sum -c SHA256SUMS-appimage.txt`. The `.zsync` file is update metadata for the matching AppImage, not a program to launch. Restart Recharge after updating.

- [Gear Lever](https://gearlever.mijorus.it/docs/overview/) is recommended for graphical installation, menu integration and update management;
- [AM/AppMan](https://github.com/ivan-hc/AM) is the CLI alternative.
- Alternatively you can use:
  - [AppImageLauncher](https://github.com/TheAssassin/AppImageLauncher) to integrate AppImages into your application launcher with one click, and manage, update and remove them from there.
  - [AppImageUpdate](https://github.com/AppImageCommunity/AppImageUpdate) to update your AppImages in a decentral way using information embedded in the AppImage itself; no central repository is involved. A Rust implementation can be found [here](https://github.com/pkgforge-dev/AppImageUpdate).

The AppImage build includes `gh-releases-zsync` update information and a matching `.AppImage.zsync` delta control file.

See the [AppImage release and update requirements](doc/requirements/2026-11-17_appimage-release.md) for build commands, the Linux baseline, manager setup and the paired-publication process. Online updates require the matching assets in a public GitHub release.

### Install the standalone Flatpak

```bash
sha256sum -c SHA256SUMS-flatpak.txt
flatpak install --user ./recharge-ai-task-1.2-x86_64.flatpak
flatpak run io.github.mikkovedru.recharge_ai_task
```

This package uses the Freedesktop 26.08 runtime and launches Recharge as your user on the host, with the same access to native providers and the desktop as the Linux executable. The download is a direct-distribution bundle. See the [Flatpak packaging and verification notes](doc/investigations/2026-11-23_flatpak-release.md) for permissions and publication status.

## Choose targets and start monitoring

1. Open your AI app and sign in. For Codex quota checks, install and sign in to [Codex CLI](https://github.com/openai/codex) with the corresponding account. Claude Code uses its subscription login. Muse Code requires a subscription and a working `muse usage --json` command (integration tested with 1.4.13). Google Antigravity uses `agy usage --json` for quota checks (live-tested with `agy 1.5.25`).
2. Open Recharge AI-task. Select the chats to receive recovery signals and enable **Send message**, **Resume goal** (Codex and Antigravity), or both in **Targets & actions**. With both enabled, Goal handling finishes first, then the message is attempted even if Goal activation fails or is unconfirmed. Each action uses its own allowance.
3. Review each target's message, grace period and signal allowances, and optionally add ordered follow-up messages or goals in the **Queued next** tab (pushed natively into Codex's thread queue while running, or dispatched automatically by Recharge when the current turn/goal finishes on Antigravity, Claude Code, Muse Code, and Codex goals), then start monitoring. Provider filters change visibility; hidden targets retain their plans. Window and queued new-chat rows are badged `[Window]` and `[New chat]` in the lists, while follow-ups stay grouped under their parent chat card in a visually separated strip.
4. Recharge waits for exhausted quota to become usable, waits the grace period (60 seconds by default), and checks again before sending the selected actions. Monitor progress and failures in the provider status and activity log.

Local Claude Code, Muse Code, and Antigravity CLI (`agy`) sessions can be resumed by their exact session/conversation ID. For Claude and Muse, an already active session is not taken over; use a wrapped terminal for an interactive session that should keep running. For Antigravity, both `agy` CLI chats (`agy --conversation <id> --print=...`) and Antigravity Desktop chats (`agy acp --gemini-dir=... --app-data-dir=antigravity --stdio`) deliver messages and `/goal` resumes headlessly even when Antigravity Desktop or `agy` has not been started by the user; when an Antigravity Desktop chat is already open as the active tab, Recharge delivers directly to the active Desktop window using its configured send shortcut (`Enter` or `Ctrl+Enter`) and verifies in SQLite that a new user turn started before logging success. Claude Desktop uses selected window targets (the currently open chat with a focused composer). Muse consumer app/browser chats are not supported targets.

**New chat…** (`Ctrl+N`) supports optional AI model and reasoning-effort or variant selection across all six providers (`codex`, `claude`, `muse`, `antigravity`, `gemini`, `opencode`). Leave fields on **Provider default** to use each provider's own default. Saved choices are shown read-only in **Targets & actions** and cannot be edited in place after queuing (remove the queued task and create a new one to change them); they apply only to new-chat creation and are not sent when continuing existing chats.

## Terminal commands

Run these beside the Linux executable. On Windows replace `./recharge-ai-task` with `.\recharge-ai-task-cli.exe`.

```bash
./recharge-ai-task --version
./recharge-ai-task quota
./recharge-ai-task targets --json
./recharge-ai-task watch
./recharge-ai-task run --goal
./recharge-ai-task run --provider claude
./recharge-ai-task run --provider gemini
./recharge-ai-task run --provider antigravity
./recharge-ai-task run --provider opencode
./recharge-ai-task run --provider muse
./recharge-ai-task configure
./recharge-ai-task --help
```

Settings’ **Default terminal AI** buttons choose the provider used by the tray’s **Start [provider] terminal (auto-continue)** action and by `run` or `quota` when `--provider` is omitted. A new terminal uses that provider’s saved executable and arguments. Save settings to apply the choice. Dashboard discovery and Desktop watch use all installed providers and selected targets; models and sign-in remain configured in each AI tool.

`run` wraps a provider CLI in a terminal and sends its continuation after quota recovery. Keep that terminal open. Put provider arguments after `--`, for example `./recharge-ai-task run --provider claude -- --resume SESSION_ID`. `watch` uses the saved desktop targets. Every command has `--help`.

Google Antigravity: install and sign in to [Antigravity CLI](https://antigravity.google/docs/getting-started?tab=cli) (`agy`) and/or the Antigravity desktop app. Recharge checks Antigravity's two independent quota providers (`Gemini` and `Claude/GPT`, including 5-hour and weekly buckets) via `agy usage --json` (`./recharge-ai-task quota --provider antigravity`, the dashboard Antigravity tab, the tray, and Desktop watch) and only reports `Quota exhausted` when both quota providers are exhausted. Recharge discovers both `agy` CLI and Antigravity Desktop conversations with native `~/.gemini/config/projects/` projects, `/goal` status and `Resume goal` support, native project and new-chat creation (with Message and/or `/goal`), Antigravity desktop windows, and wrapped interactive terminals (`./recharge-ai-task run --provider antigravity`). Set a custom `agy` path with `--antigravity PATH`, `ANTIGRAVITY_CLI_PATH`, or Settings. Both messages and `/goal` resumes work even when Antigravity Desktop or `agy` has not been started by the user: `agy` CLI chats resume via `agy --conversation <id> --print=...` and unstarted or background Antigravity Desktop chats resume headlessly via `agy acp --app-data-dir=antigravity --stdio`. See the [Antigravity and `agy` verification notes](doc/investigations/2026-12-05_antigravity-and-agy-verification.md).

Google Gemini CLI: install and sign in to [Gemini CLI](https://geminicli.com/docs/get-started/authentication/) (`gemini`). Recharge discovers local Gemini chats (titles, projects and directories) from Gemini's own storage, continues selected chats headlessly with `gemini --resume <id> -p`, opens them, creates new chats headlessly, and dispatches queued follow-up messages when a chat is idle. Set a custom executable with `--gemini PATH`, `GEMINI_CLI_PATH`, or Settings. Gemini has no machine-readable shared quota endpoint in this integration, so no quota percentages are shown (use `/stats` inside Gemini for its native usage view) and automatic monitoring resumes only chats whose last turn ended with a quota/rate-limit error, after the grace period. Wrapped terminals (`./recharge-ai-task run --provider gemini`) remain supported with explicit supported reset times in stopped usage/quota-limit banners; native retries, model fallback and choice dialogs stay in control, and typing cancels the pending continuation. Codex Goal actions are unavailable. See [Google integration design and limits](doc/architecture/2026-11-11_google-terminal-providers.md) and the [Gemini/Muse dashboard investigation](doc/investigations/2026-12-10_gemini-and-muse-dashboard.md).

OpenCode: install and sign in to [OpenCode](https://opencode.ai/docs/cli/). Recharge discovers local OpenCode chats (titles, projects and directories) from OpenCode's own storage, continues selected chats headlessly through OpenCode's session API (`opencode api post /api/session/<id>/prompt`, exact message text, admission confirmed immediately with the admitted message ID, so there is no waiting for the model turn to finish), opens them in a terminal, creates new chats through the same API, and dispatches queued follow-up messages when a chat is idle. Set a custom executable with `--opencode PATH` or `OPENCODE_CLI_PATH`, or save it with `configure --provider opencode --opencode PATH`. Dashboard settings and the tray can also configure and launch OpenCode. Provider filter buttons wrap when needed, and OpenCode stays last. OpenCode has no single shared quota: the model provider configured inside OpenCode decides limits, so the dashboard shows no invented quota percentages, and automatic monitoring resumes only chats whose last turn ended with a quota/rate-limit error (after the grace period) plus idle follow-ups and queued new chats. **Send now** works any time a chat is not already running elsewhere. OpenCode has no native Goals, so Goal actions stay unavailable. Wrapped interactive terminals (`./recharge-ai-task run --provider opencode`) remain supported: automatic continuation there requires a terminal usage/rate-limit message with an explicit reset time (“try again in/at”, “resets at”, “retry after”), followed by the configured grace period; native automatic retries suppress extra prompts and typing during the wait cancels the pending prompt. Servers and remote attachment are outside this integration. See the [OpenCode V2 session investigation](doc/investigations/2026-12-10_opencode-v2-sessions.md).

The Gemini and OpenCode provider tabs show live Recharge-wrapped terminal sessions, detected reset/grace countdowns, native-retry ownership, typing cancellations and sent continuation counts. These are process-scoped observations, not account-wide quota measurements; unwrapped terminals are outside this view.

## Compatibility and limits

The GUI was tested on **Linux Mint 22.3 “Zena” Cinnamon**, the [latest stable Linux Mint release](https://linuxmint.com/download.php) as of 2026-11-10.

- **Linux:** release builds target compatible x86_64 Debian / Ubuntu / Mint systems with glibc 2.39 or later (Ubuntu 24.04 / Mint 22 baseline). Other distributions require testing.
- **X11 / XWayland:** window input needs `xdotool`. Prefer Codex chat-ID targets when available.
- **Wayland:** the dashboard and chat messages work without X11. Window delivery requires accessible composer and Send controls in the target app. The tray needs AppIndicator/StatusNotifier support; GNOME may need an extension.
- **Codex Resume goal:** requires Codex under X11 or XWayland, accessibility and a clipboard manager. Native Wayland Goal controls are not supported. Use **Send message** for a native Wayland Codex window.
- **New-chat model and effort limits:** Gemini CLI has no CLI effort or thinking flag (configure `modelConfigs.customAliases` in Gemini's `settings.json` and enter that alias in **Model**; Recharge does not edit `settings.json`, and Gemini CLI was not installed locally so its support is fixture-verified only). OpenCode uses provider-defined variants that require a `provider/model` ID (`opencode models` does not list variants). Claude Code has no CLI model-listing command (aliases plus manual model ID entry). Muse model listing (`muse exec --list-models`) requires `muse login` or `META_API_KEY`. Many Antigravity (`agy`) model IDs already encode effort tiers, and `agy models` queries the language server (which can take several seconds). Codex passes `model` and `config.model_reasoning_effort` at `thread/start`, while first-turn delivery uses `inheritThreadSettings: True` or desktop tools (no override). See [New-chat model and effort selection](doc/investigations/2026-12-22_new-task-model-and-effort-selection.md).
- Desktop integrations depend on provider versions and, for Codex chat routing, private desktop interfaces. Unsupported or ambiguous targets can fail. An uncertain send is not retried automatically. Prompt acceptance does not guarantee the task completed or eliminate later permission requests.
- This tool continues work after limits recover; it does not bypass quotas. Review target messages and permissions before enabling automatic actions.

Settings and logs are local, normally under `~/.recharge-ai-task/` (Windows: `%USERPROFILE%\.recharge-ai-task\`). `RECHARGE_AI_TASK_CONFIG_DIR` selects an isolated profile. Existing settings from the original project are imported on first launch without deleting the originals.

## Limitations

1. Windows (tray, CLI) requires more testing.

2. Not all AI providers were extensively tested.

If you encounter problems, please fix and make a PR. Let's make this program complete!

## More information

- [GitHub repository and source](https://github.com/mikkovedru/recharge-ai-task)
- [Report a bug or request a feature](https://github.com/mikkovedru/recharge-ai-task/issues)

- [Target discovery, delivery and compatibility](docs/target-selection.md)
- [Provider integration design](doc/architecture/2026-11-07_unified-provider-chats.md)
- [New chat creation architecture](doc/architecture/2026-12-01_new-chat-creation.md)
- [New-chat model and effort selection and provider limits](doc/investigations/2026-12-22_new-task-model-and-effort-selection.md)
- [Provider API use, Claude OAuth quota monitoring and alternatives](doc/investigations/2026-12-11_provider-api-usage-and-alternatives.md)
- [Queued follow-up messages/goals and chat UX decisions](doc/decisions/2026-12-07_queued-followups-and-chat-ux.md)
- [Builds, release formats and publishing](RELEASE.md)
- [Contributing and source setup](CONTRIBUTING.md)
- [Source distribution and license](OPEN_SOURCE.md)

Based on [Autumnpoem/codex-autocontinue](https://github.com/Autumnpoem/codex-autocontinue).

Recharge AI-task adds the multi-provider dashboard, target controls, quota monitoring, tray integration and verified delivery paths maintained here.
