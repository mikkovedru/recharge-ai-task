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
- Fit up to five queued follow-ups by default. Drag the divider or use its arrow-key controls to resize the list; double-click to reset. Empty queues no longer leave a blank list stripe, and the queued editor no longer squeezes recipient rows out of view.
- Retain per-chat send limits, custom messages and queued-chat accounting during OpenCode/Gemini recovery. Removed recipients are not restored from stale worker settings. Checkpoints prevent replaying the same handled or uncertain quota-stopped turn after a worker restart.
- Correct Gemini profile paths and JSON/JSONL quota-state parsing. Keep unfinished OpenCode turns busy, validate legacy chat identities, preserve distinct project directories, and recognize running OpenCode and named Muse attach owners.
- Restore Codex chat status discovery and message routing after the ChatGPT desktop update replaced its routing API. The replacement connection verifies the desktop profile, local host and exact chat ID; older desktop versions retain their existing routing path. Native Goal recovery requests renderer accessibility on demand, and distinguishes an unexposed chat renderer from a missing sidebar.
- Recover delivery-ledger initialization when multiple Recharge processes open or migrate the same database at once. Bounded retries handle SQLite contention while preserving send allowances and one-use message accounting.
- Document provider API boundaries, credential use and quota alternatives in the [provider API investigation](../doc/investigations/2026-12-11_provider-api-usage-and-alternatives.md).
- Improve Windows test compatibility and Linux GTK/X11 test reliability. GUI checks distinguish Gemini send allowances from shared quota and terminal countdowns, wait for layout restoration and settled provider-button geometry, and stop background refreshes before measuring wrapping.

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

The updated Codex desktop adapter supports metadata reads and message calls. Existing native Goals resume through the desktop Resume Goal control, with read-only persisted state checks when the shared daemon is absent. Native accessibility is required; Goal creation and native queue operations still need their daemon. Live discovery was verified for all 66 saved chats on the affected machine, and user logs confirmed a message acknowledgement. Goal recovery and active-turn behavior have fixture coverage; actual native Goal activation on the updated desktop remains unverified pending explicit approval of the saved Goal’s full scope. See [desktop compatibility details](../doc/investigations/2026-12-12_desktop-app-tools-routing.md).

Gemini integration is covered by storage fixtures and fake CLI tests, not a live authenticated Gemini run. Native provider behavior and interactive Windows tray use remain separate manual verification targets. See the [provider review](../doc/investigations/2026-12-11_provider-review-before-1.2.md) for parsing boundaries and the reasons for the safety fixes.

See the [README](../README.md) for use and installation, and the [release guide](../RELEASE.md) for packaging and verification.
