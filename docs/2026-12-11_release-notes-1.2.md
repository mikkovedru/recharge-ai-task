# Recharge AI-task 1.2

<p align="center">
  <img src="assets/logo-lockup.png" width="240" alt="Recharge AI-task logo">
</p>

Version 1.2 expands local chat support and makes monitored delivery safer. Provider tools must be installed and signed in separately.

## Changes since 1.1

- Discover and continue local OpenCode and Gemini CLI chats from the dashboard. OpenCode session-API delivery preserves exact message text and confirms admission without waiting for the model's whole turn. Gemini continuation uses its saved session ID and checks for a newly persisted user turn.
- Discover Antigravity Desktop and agy CLI chats, projects, quota groups and native `/goal` states. Headless desktop delivery uses agy ACP where supported.
- Queue new chats in named projects. Queue ordered follow-up messages and supported native Goals for existing chats, separately from current recovery instructions.
- Keep custom and default message edits live during monitoring. Show project context, per-action readiness and separate Message/Goal statuses in target rows and delivery logs.
- Fit up to five queued follow-ups by default. Drag the divider or use its arrow-key controls to resize the list; double-click to reset. Empty queues no longer leave a blank list stripe.
- Retain per-chat send limits, custom messages and queued-chat accounting during OpenCode/Gemini recovery. Removed recipients are not restored from stale worker settings. Checkpoints prevent replaying the same handled or uncertain quota-stopped turn after a worker restart.
- Correct Gemini profile paths and JSON/JSONL quota-state parsing. Keep unfinished OpenCode turns busy, validate legacy chat identities, preserve distinct project directories, and recognize running OpenCode and named Muse attach owners.
- Improve Windows test compatibility and Linux GTK/X11 test reliability.

## Downloads

| Platform | File |
| --- | --- |
| Linux x86_64 portable | `recharge-ai-task-1.2-linux-x86_64.zip` or `recharge-ai-task` |
| Debian, Ubuntu or Mint x86_64 | `recharge-ai-task_1.2_amd64.deb` |
| Linux x86_64 AppImage | `recharge-ai-task-1.2-x86_64.AppImage` and its matching `.zsync` |
| Linux x86_64 Flatpak | `recharge-ai-task-1.2-x86_64.flatpak` |
| Windows x86_64 | `recharge-ai-task-1.2-windows-x86_64.zip` |

Linux packages retain the glibc 2.39 baseline. Windows provides a tray executable and a separate console executable, not the Linux GTK dashboard. Verify the matching SHA-256 manifests before use.

## Limits

Gemini and OpenCode have no shared account-wide quota check in this integration and no native Goal actions. Their monitors retry quota/rate-limit-stopped chats after the grace period; they do not prove that the configured model provider has recovered. Queued follow-ups wait for an idle/saved chat. OpenCode builds without the session API use a CLI fallback only for prompts whose whitespace can be preserved; upgrade OpenCode to send multiline or specially spaced prompts.

Gemini integration is covered by storage fixtures and fake CLI tests, not a live authenticated Gemini run. Native provider behavior and interactive Windows tray use remain separate manual verification targets. See the [provider review](../doc/investigations/2026-12-11_provider-review-before-1.2.md) for parsing boundaries and the reasons for the safety fixes.

See the [README](../README.md) for use and installation, and the [release guide](../RELEASE.md) for packaging and verification.
