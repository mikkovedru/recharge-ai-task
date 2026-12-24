# Recharge AI-task — Code and Architecture Review

- **Reviewed version:** `1.2`, `master` branch snapshot, commit `0373ef600e9ad1e884167a2766d0ad0c211ab83f`, dated `2026-12-20`.
- **Document recorded:** `2026-12-23` (permanent record of the independent review covering application architecture, provider integrations, recovery algorithms, persistent storage, GTK interface, terminal wrappers, concurrency, error handling, security, documentation, packaging, and automated tests).
- **Status tracking updated:** `2026-12-24` through commit `4562b86` on `master` (recorded in `af95a25`, followed by 50 atomic implementation and fix commits).
- **Scope limitations:** Based on commit `0373ef600e9ad1e884167a2766d0ad0c211ab83f`, not a separately fetched GitHub version. Does not include live deliveries against actual AI provider accounts, native Windows testing, a complete desktop-environment integration run outside Xvfb, or live runs of unbundled external static-analysis binaries (`ruff`, `pyright`, `mypy`, `bandit`, `radon`, `pip-audit`) in the offline environment. Independently reproduced issues and source-level findings are distinguished throughout.

## Implementation Status Overview

This summary table tracks every actionable review item across Sections 2 through 10 with its current status and implementing commit hash(es) on `master`. Items in Section 13 are explicitly rejected and excluded from implementation.

| Item | Area / Summary | Priority | Implementation Status | Commit Hash(es) |
| --- | --- | --- | --- | --- |
| 2.1 | Codex quota verification profile scoping | P0 | Implemented | `dfe8431` |
| 2.2 | Prevent silent deletion of Codex native-queued follow-ups | P0 | Implemented | `37627a6`, `6fc4bb8` |
| 2.3 | Process-safe file locking for concurrent config writes | P1 | Implemented | `282d142` |
| 2.4 | Independent per-profile recovery checkpoints | P1 | Implemented | `9be7093`, `b8f4fcc` |
| 2.5 | Compact tray status IPC payloads | P1 | Implemented | `1c4dd34`, `70912b0`, `698df2f` |
| 2.6 | Private filesystem permissions (`0700`/`0600`) on local stores | P1 | Implemented (Linux verified; Windows ACLs unverified) | `37f75f3`, `b8f4fcc` |
| 2.7 | Cancel pending Codex terminal recovery on manual user input | P1 | Implemented | `bff7bfc` |
| 2.8 | Process identity (`pid` + `created_at`) for queue ownership | P1 | Implemented | `921df07` |
| 2.9 | Fail closed when live target settings are empty or unreadable | P1 | Implemented | `01c6a59` |
| 2.10 | Queued new-chat grace period from per-task `queued_at` | P1 | Implemented | `6432a98` |
| 2.11 | Durable retry records for OpenCode and Gemini recovery | P1 | Implemented | `1b6ff2d` |
| 3.1 | `ProviderAdapter` protocol, `ProviderCapabilities`, and `PROVIDER_REGISTRY` | P1 | Implemented | `a2b00b5`, `73a9cd9` |
| 3.2 | Split `Target` into `SessionIdentity`, `SessionSnapshot`, and `RecoveryPolicy` | P1 | Implemented | `93b0976` |
| 3.3 | Decompose largest backend and GTK UI modules by responsibility | P1 | Implemented | `6731e40`, `5ddf86b` |
| 3.4 | Unify recovery, follow-up, and new-chat scheduling lifecycle | P1 | Implemented | `62c2260` |
| 3.5 | Replace string-based internal statuses with `TaskStatus` enum | P1 | Implemented | `12d9188` |
| 3.6 | Introduce `DeliveryOutcome` enum and action-level outcomes | P1 | Implemented | `c6649f7` |
| 4.1 | Filter OpenCode single-session validation queries by session ID | P1 | Implemented | `4addea6` |
| 4.2 | Skip redundant SQLite schema initialization on initialized DBs | P1 | Implemented | `59ad293`, `b8f4fcc` |
| 4.3 | Batch per-target database lookups with bulk snapshots | P2 | Implemented | `1623074` |
| 4.4 | Move synchronous storage work off the GTK main thread | P1 | Implemented | `7cb8057` |
| 4.5 | Revision-based change tracking across state stores and tray IPC | P1 | Implemented | `70912b0`, `698df2f` |
| 4.6 | Bounded, capability-aware concurrent delivery execution | P2 | Implemented | `301832d` |
| 4.7 | Bounded LRU cache for provider session inventories | P2 | Implemented | `3845c53`, `6731e40` |
| 4.8 | Centralized `TimeoutPolicy` and `BackoffPolicy` contract | P2 | Implemented | `0b1525c` |
| 5.1 | Consolidate Recharge-owned SQLite state into `recharge.sqlite` | P2 | Implemented | `b8f4fcc` |
| 5.2 | Durable pre-dispatch idempotency keys | P0/P1 | Implemented | `007ca8f`, `0c5a68b` |
| 5.3 | Controlled retention policies and storage cleanup API/CLI | P2 | Implemented (backend API + CLI; GUI dialog tracked under 7.14) | `ed2bd66`, `4562b86` |
| 6.1 | Centralized fail-closed execution policy gate | P1 | Implemented | `a268403` |
| 6.2 | Typed execution errors and tightened `except Exception` boundaries | P1 | Implemented | `188bff3`, `4e07893` |
| 6.3 | Strengthen terminal-output parsing (`parser.py`) | P1 | Implemented | `86177b7` |
| 6.4 | Enforce provider-native permission controls in shared contract | P1 | Implemented | `a2b00b5` |
| 6.5 | Prompt logging privacy levels, credential redaction, rotation, diagnostics | P1 | Implemented | `30a5947`, `4562b86` |
| 7.1 | GUI: Provider/profile selector | P1 | Not done | — |
| 7.2 | GUI: Upcoming operations timeline | P1 | Implemented | `8442c60` |
| 7.3 | GUI: Uncertain-delivery resolution panel | P1 | Not done | — |
| 7.4 | GUI: Dry-run mode | P1 | Not done | — |
| 7.5 | GUI: Pause all button | P1 | Implemented | `6aefed8`, `698df2f` |
| 7.6 | GUI: Per-provider pause | P1 | Implemented | `6aefed8`, `698df2f` |
| 7.7 | GUI: Queue cancellation status | P1 | Implemented | `6fc4bb8`, `37627a6` |
| 7.8 | GUI: Global execution history | P2 | Implemented | `9f4df8a` |
| 7.9 | GUI: Search and advanced filters | P2 | Not done | — |
| 7.10 | GUI: Target groups | P2 | Not done | — |
| 7.11 | GUI: Saved recovery presets | P2 | Not done | — |
| 7.12 | GUI: Command palette | P2 | Not done | — |
| 7.13 | GUI: Native notification actions | P2 | Not done | — |
| 7.14 | GUI: Storage management dialog | P2 | Not done (backend API & CLI implemented in `ed2bd66`) | — |
| 7.15 | GUI: Provider compatibility dashboard | P2 | Implemented | `8a4499e` |
| 7.16 | GUI: Windows dashboard parity | P2 | Not done | — |
| 8.1 | Advanced quota and delivery budgets | P2 | Implemented | `5ac3eb8` |
| 8.2 | Task dependencies and conditional workflows | P2 | Implemented | `6079199` |
| 8.3 | Cross-provider workflows | P3 | Not done | — |
| 8.4 | Webhooks and local automation API (Unix-socket REST) | P2 | Not done | — |
| 8.5 | Power management integration | P2 | Implemented | `7892538` |
| 9.1 | Investigate and harden review-flagged timing/subprocess tests | P1 | Implemented | `6fe50eb` |
| 9.2 | Static analysis tooling configuration and automated quality checks | P2 | Implemented (config + AST gate + CI; external binaries not installed offline) | `d6827d6` |
| 9.3 | Capability-driven provider contract test suite | P1 | Implemented | `73a9cd9` |
| 9.4 | Hypothesis property-based state-machine tests | P2 | Implemented | `9f8b669` |
| 9.5 | Crash-recovery fault injection tests | P2 | Implemented | `c70d3a6` |
| 9.6 | Automated performance regression benchmarks | P2 | Implemented | `c177215`, `b8f4fcc` |
| 10.1 | Packaging: Signed release checksums | P1 | Not done | — |
| 10.2 | Packaging: SBOM generation | P1 | Not done | — |
| 10.3 | Packaging: Reproducible build lockfiles | P1 | Not done | — |
| 10.4 | Packaging: Automated package install smoke tests | P1 | Not done | — |
| 10.5 | Packaging: Upgrade migration tests across package versions | P1 | Not done (unit-level SQLite migration tests exist in `b8f4fcc`) | — |
| 10.6 | Packaging: Python 3.13+ CI matrix | P2 | Not done | — |
| 10.7 | Packaging: ARM64 builds | P2 | Not done | — |
| 10.8 | Packaging: Flathub publication and minimized Flatpak permissions | P2 | Not done | — |
| 10.9 | Packaging: RPM packages | P3 | Not done | — |

### Summary of Items Not Done Yet

The following items from the review remain unimplemented (deferred for future decision):

- **GUI / UX (10 items):** `7.1` Provider/profile selector (including multi-profile Codex UI quota rollup), `7.3` Uncertain-delivery resolution panel (GUI for `IdempotencyStore.resolve_uncertain`), `7.4` Dry-run mode, `7.9` Search and advanced filters, `7.10` Target groups, `7.11` Saved recovery presets, `7.12` Command palette, `7.13` Native notification actions, `7.14` Storage management GUI dialog (backend API and `storage` CLI are implemented), and `7.16` Windows dashboard parity.
- **New Features (2 items):** `8.3` Cross-provider workflows and `8.4` Webhooks and local Unix-socket automation API.
- **Packaging and Distribution (9 items):** `10.1` Signed release checksums, `10.2` SBOM, `10.3` Reproducible build lockfiles, `10.4` Automated package install smoke tests, `10.5` Package-level upgrade migration tests, `10.6` Python 3.13+ CI, `10.7` ARM64 builds, `10.8` Flathub publication with minimized/documented Flatpak host permissions, and `10.9` RPM packages.
- **Partial / Environment-Limited Verification Notes:**
  - `2.6`: Linux `0700`/`0600` permissions are implemented and verified; Windows user-only filesystem ACLs were not tested on a Windows host.
  - `6.3`: `parser.py` is hardened and tested; provider-specific terminal watcher subclasses in `claude.py`, `muse.py`, `google_ai.py`, and `opencode.py` can optionally be migrated to delegate directly to `TerminalBuffer` / `detect_limit_event` in a future cleanup.
  - `9.2`: `pyproject.toml` configs, `scripts/check_quality.py`, and CI integration are implemented and passing; external tools (`ruff`, `pyright`, `mypy`, `bandit`, `radon`, `pip-audit`) are not installed in the offline sandbox and were not run live.

## 1. Overall Assessment

The project has grown beyond a quota-recovery utility into a **multi-provider AI task scheduler and orchestration application**. Its architecture has not fully caught up with that evolution.

| Metric | State at `0373ef6` |
| --- | --- |
| Application Python modules | 81 |
| Application Python lines | 21,139 |
| Python test modules | 118 |
| Test code lines | 20,015 |
| Test-to-application code ratio | 95% |
| Supported AI providers | 6 |
| Broad `except Exception` handlers | 147 |
| Largest function | 421 lines |
| Largest module | 1,839 lines |

### Qualitative Assessment by Area (at `0373ef6`)

These ratings are qualitative assessments based on source inspection at `0373ef6`, not formal benchmark scores.

| Area | Rating | Main observation |
| --- | --- | --- |
| Functionality | 8/10 | Extensive functionality across six providers |
| Automated testing | 8/10 | Substantial tests, including concurrency and desktop integration |
| Documentation | 9/10 | Particularly strong architecture and investigation documentation |
| Error handling | 7/10 | Good distinction between confirmed and uncertain delivery, but inconsistent enforcement |
| Maintainability | 5/10 | Increasing complexity and responsibilities concentrated in several large modules |
| Extensibility | 5/10 | Adding providers requires changes throughout the application |
| Data integrity | 6/10 | Good transactional foundations, but multiple independent state stores |
| Concurrency | 5/10 | Some well-protected operations, others vulnerable to races |
| Performance architecture | 6/10 | Previous optimizations are valuable, but considerable polling and redundant work remain |
| Security and privacy | 5/10 | Good native permission preservation, insufficient protection of local data |
| Packaging | 8/10 | Broad distribution support and dedicated integration tests |

**Strategic conclusion:** Do not rewrite the application or replace GTK. Progressively refactor it, prioritizing delivery correctness, persistent state, and provider abstraction before adding substantially more functionality.

## 2. Bugs and Correctness Problems

| Priority | Meaning |
| --- | --- |
| P0 | Incorrect or potentially unintended AI task execution |
| P1 | Important functional, reliability, or privacy problem |
| P2 | Performance, maintainability, or secondary functional problem |
| P3 | Minor improvements and polish |

### 2.1. Codex Quota Verification Can Use the Wrong Profile

- **Priority:** P0 — reproduced
- **Files (at `0373ef6`):** `session_catalog.py:897-923`, `watch.py:337-339`, `quota.py:298`
- **Implementation status:** Implemented
- **Commit hash:** `dfe8431`

The application supports discovering Codex chats from different profiles, but the quota-monitoring implementation does not consistently distinguish them. `quota_profile_matches()` explicitly checks the profile of a queued new Codex chat, while existing Codex thread targets bypass that check:

```python
if target.kind != "session" and target.new_chat is None:
    return True
```

Meanwhile, `fetch_quota()` starts an app-server without specifying the target's `CODEX_HOME`. Reproduced result:

```text
Current quota profile: profile-a
Selected Codex chat: profile-b
quota_profile_matches(): True
```

The application can therefore observe quota recovery for profile A and attempt to continue a chat belonging to profile B. The provider still enforces its own quota, but Recharge makes its scheduling decision using the wrong information.

**Recommended fix:** Scope monitoring by provider and profile rather than provider alone, using a frozen `ProviderIdentity(provider, profile, account_id=None)` referenced by every quota snapshot, delivery target, monitoring worker, and recovery checkpoint. Profiles known to share the same account quota can optionally share a quota worker.

### 2.2. Deleting a Native Queued Message Does Not Cancel It in Codex

- **Priority:** P0 — reproduced at the local persistence layer
- **Files (at `0373ef6`):** `followup_queue.py:388-398`, `recipient_ui.py:1626-1635`, `recipient_ui.py:1787-1796`
- **Implementation status:** Implemented
- **Commit hash:** `37627a6` (persistence guard and `StopTrackingDialog`), `6fc4bb8` (explicit cancellation status badges)

The GUI provides a Delete button for items already submitted to Codex's native queue, but `delete_followup()` only removes the SQLite record (`DELETE FROM followups WHERE id=?`) with no native cancellation operation. Creating a simulated `native_queued` item and deleting it returned success and stopped tracking the item, even though Codex may still execute the submitted message.

**Recommended fix:** Distinguish **cancellation of work** from **deletion of its local record**:

| Item state | Delete behavior |
| --- | --- |
| Locally queued | Delete immediately |
| Dispatching | Prevent deletion |
| Natively queued | Cancel through provider and verify cancellation |
| Native cancellation unsupported | Disable Delete or explicitly offer "Stop tracking" |
| Uncertain | Require inspection or explicit confirmation |
| Completed | Remove local history |

### 2.3. Concurrent Configuration Writes Can Overwrite Unrelated Changes

- **Priority:** P1 — reproduced
- **Files (at `0373ef6`):** `config.py:114-125`, `target_ui.py:1684-1708`, `tray.py:299-302`, `queued_chats.py:67-72`
- **Implementation status:** Implemented
- **Commit hash:** `282d142`

Configuration saves are atomic via temporary file plus `os.replace()`, which prevents partial JSON writes but does not prevent lost updates. Two independent `AppConfig.load()` instances modifying separate fields (`autostart = True` and `poll_seconds = 60`) and saving sequentially caused the second writer to overwrite `autostart` back to `False`.

**Recommended fix:** Short-term, introduce a process-safe lock around the complete read-modify-write transaction and targeted field updates (`settings.update(...)`). Long-term, migrate mutable settings and target preferences into a transactional SQLite repository.

### 2.4. Recovery History Changes Identity When Providers or Profiles Are Added

- **Priority:** P1 — underlying behavior reproduced
- **Files (at `0373ef6`):** `watch_state.py:12-25`, `tray.py:174-177`, `watch.py:569-645`
- **Implementation status:** Implemented
- **Commit hash:** `9be7093` (per-profile checkpoint scoping), `b8f4fcc` (migrated into `recharge.sqlite` `watch_state` table)

The recovery checkpoint filename depends on the combined set of monitored provider profiles. Adding or removing a profile changes the checkpoint filename, causing Recharge to load a different checkpoint and lose continuity with active recovery state (forgotten quota observations, lost recovery progress, skipped work, or repeated attempts).

**Recommended fix:** Key watch state checkpoints independently per `(provider, profile)` so changing one provider or profile does not alter another's checkpoint identity.

### 2.5. Tray Communication Fails with Sufficiently Large Messages

- **Priority:** P1 — reproduced
- **Files (at `0373ef6`):** `tray_control.py:14`, `tray_control.py:17-25`, `tray_control.py:43-59`, `tray.py:510-518`
- **Implementation status:** Implemented
- **Commit hash:** `1c4dd34` (digest-based payload compaction), `70912b0` (`PROTOCOL_VERSION=2` revision metadata), `698df2f` (cached `AppConfig` reuse)

`tray_control.py` caps IPC messages at `MAX_MESSAGE = 65536`, while the tray returns complete watch settings including the default message and every custom message. Supplying a 70,000-character custom prompt reproduced `RuntimeError: Invalid tray control response`. Multiple moderately sized custom messages can hit the same cap.

**Recommended fix:** Do not merely raise the limit. Return compact revision-based status metadata (`protocol_version`, `settings_revision`, `applied_revision`, `monitoring`, `providers`) instead of sending every prompt back every two seconds.

### 2.6. Local Databases Containing Prompts Have Overly Permissive Filesystem Permissions

- **Priority:** P1 — reproduced on Linux
- **Files (at `0373ef6`):** `config.py:23-28`, `activity.py:12-38`, `delivery_policy.py:55-83`, `followup_queue.py:117`, `queued_chats.py:15-18`
- **Implementation status:** Implemented (Linux `0700`/`0600` verified; Windows ACLs unverified on Linux host)
- **Commit hash:** `37f75f3` (`fs_security.py` enforcement across stores), `b8f4fcc` (applied to unified `recharge.sqlite`)

| File or directory | Actual permissions (at `0373ef6`) | Recommended |
| --- | --- | --- |
| Configuration directory | `0755` | `0700` |
| `config.json` | `0600` | `0600` |
| `delivery.sqlite` | `0644` | `0600` |
| Follow-up database | Default SQLite permissions | `0600` |
| New-chat database | Default SQLite permissions | `0600` |

`delivery.sqlite` contains prompt text, chat titles, project names, and delivery history.

**Recommended fix:** Enforce private permissions (`0700` directories, `0600` files) on creation, migrate existing user-owned files, and cover SQLite journal, WAL, and SHM sidecar files. On Windows, apply equivalent user-only filesystem ACLs.

### 2.7. Codex Terminal Monitoring Does Not Respect Manual-Input Cancellation Consistently

- **Priority:** P1 — identified through source inspection
- **File (at `0373ef6`):** `wrapper.py:390-400`
- **Implementation status:** Implemented
- **Commit hash:** `bff7bfc`

The wrapper installs an input proxy on `stdin` for `("claude", "muse", "gemini", "antigravity", "opencode")`, excluding `codex`, and `wait_for_quota_recovery()` does not receive the `user_input` cancellation event. Manually typing into Codex while waiting can fail to cancel pending automatic continuation.

**Recommended fix:** Make manual-input cancellation a shared feature for all terminal providers, including Codex, and pass `user_input` into `wait_for_quota_recovery()`.

### 2.8. Queue Ownership Relies on Process IDs

- **Priority:** P1
- **Files (at `0373ef6`):** `delivery_policy.py:168-187`, `followup_queue.py:161-174`, `queued_chats.py:86-90`
- **Implementation status:** Implemented
- **Commit hash:** `921df07`

Several recovery paths check whether an interrupted operation is still owned by a live process using only its PID. Because operating systems reuse PIDs, an unrelated process can inherit a dead PID and prevent stale-claim recovery.

**Recommended fix:** Use `psutil` (already a dependency) to pair PID with process creation time (`ProcessIdentity(pid, created_at)`) and optionally a process/worker UUID.

### 2.9. Monitoring Can Fall Back to Stale Target Selections

- **Priority:** P1
- **File (at `0373ef6`):** `watch.py:460-474`
- **Implementation status:** Implemented
- **Commit hash:** `01c6a59`

`live_targets = tuple(config.settings_provider().monitored_targets(config.provider)) or targets` causes both an empty live target list and a settings-read exception to fall back to cached `targets`.

**Recommended fix:** Separate display fallback from execution safety. If live settings show zero selected targets, process zero targets. If live settings cannot be read, withhold automatic execution rather than acting on stale selections.

### 2.10. Queued New-Chat Grace Period Is Measured from Worker Startup

- **Priority:** P1
- **File (at `0373ef6`):** `watch.py:89-185`
- **Implementation status:** Implemented
- **Commit hash:** `6432a98`

For Gemini and OpenCode, queued new chats check `now - started_at >= config.grace_seconds` using the monitoring worker's start time rather than the task's own persisted timestamp, making eligibility sensitive to worker restarts.

**Recommended fix:** Persist per-task scheduling timestamps (`queued_at`, `eligible_at`, `next_attempt_at`, `started_at`) so eligibility does not depend on worker start time.

### 2.11. OpenCode and Gemini Retry Scheduling Is Insufficiently Expressive

- **Priority:** P1
- **File (at `0373ef6`):** `watch.py:193-229`
- **Implementation status:** Implemented
- **Commit hash:** `1b6ff2d`

Providers without shared quota data track recovery attempts primarily via `fingerprint = fresh.last_active_at`, conflating session activity, quota failure identity, retry history, and allowance skips.

**Recommended fix:** Persist a durable retry record tracking failure identifier, failure category (quota, rate limit, network, auth), attempt count, next attempt backoff, provider retry hint, last outcome, and task eligibility.

## 3. Architectural Refactoring

### 3.1. Introduce a Proper Provider Adapter Architecture (P1 — highest-value architectural improvement)

- **Implementation status:** Implemented
- **Commit hash:** `a2b00b5` (`ProviderAdapter`, `ProviderCapabilities`, `PROVIDER_REGISTRY`), `73a9cd9` (`discover_executable()` missing-binary handling fix)

Provider-specific branches (`if provider == "codex": ... elif provider == "claude": ...`) are distributed across 14 modules (`config.py`, `providers.py`, `watch.py`, `wrapper.py`, `session_catalog.py`, `session_delivery.py`, `new_chat.py`, `queued_chats.py`, `target_delivery.py`, `followup_queue.py`, `target_ui.py`, `recipient_ui.py`, `cli.py`, `tray.py`). Introduce a `ProviderAdapter` protocol with explicit `ProviderCapabilities` (`shared_quota`, `native_goals`, `native_queue`, `native_queue_cancellation`, `headless_delivery`, `desktop_delivery`, `terminal_wrapper`, `multiple_profiles`) registered in a central `PROVIDER_REGISTRY` so GUI and scheduler query capabilities instead of hard-coding provider names.

### 3.2. Separate Session Identity, Observed State, and User Preferences (P1)

- **Implementation status:** Implemented
- **Commit hash:** `93b0976`

`Target` (`targets.py:22-80`) combines permanent chat identity, provider/profile identity, runtime process/IPC metadata, project metadata, observed task/goal statuses, custom messages, delivery limits, new-chat instructions, and tracking identity. Split into `SessionIdentity`, `SessionSnapshot`, and `RecoveryPolicy` so runtime state refreshes do not reconstruct or persist user preferences.

### 3.3. Break Up the Largest Modules by Responsibility

- **Implementation status:** Implemented
- **Commit hash:** `6731e40` (backend: `acp_delivery.py`, `catalog_cache.py`, `followup_store.py`), `5ddf86b` (GTK UI: `followup_ui_helpers.py`, `target_ui_helpers.py`)

Five modules accounted for roughly 32% of application code at `0373ef6`: `recipient_ui.py` (1,839 lines), `target_ui.py` (1,829 lines), `session_delivery.py` (1,288 lines), `followup_queue.py` (924 lines), and `session_catalog.py` (923 lines). Large functions included `TargetPicker.__init__()` (421), `RecipientPanel.__init__()` (375), `run_desktop_watch()` (330), `_continue_antigravity_acp()` (252), recipient `render()` (243), `run_wrapper()` (226), `load_projects()` (226), and `_render_followup_editor()` (187). Extract independently testable responsibilities rather than splitting arbitrarily.

### 3.4. Unify Recovery, Follow-Up, and New-Chat Scheduling

- **Implementation status:** Implemented
- **Commit hash:** `62c2260`

Unify overlapping concepts across `watch.py`, `queued_chats.py`, `followup_queue.py`, `wrapper.py`, `target_delivery.py`, and `delivery_policy.py` under a common task model (`SEND_MESSAGE`, `RESUME_GOAL`, `CREATE_CHAT`, `PUSH_NATIVE_QUEUE`) moving through explicit lifecycle states: `QUEUED` -> `WAITING_FOR_CONDITIONS` -> `READY` -> `CLAIMED` -> `DISPATCHED` -> `ACCEPTED` / `REJECTED` / `UNCERTAIN`.

### 3.5. Replace String-Based Internal Statuses with Enums

- **Implementation status:** Implemented
- **Commit hash:** `12d9188`

Replace business-logic comparisons against display strings (`"Running"`, `"Waiting for approval"`, `"Unavailable"`, `"Stopped by quota"`, `"Saved"`, `"Idle"`) with internal enums (`TaskStatus`) normalized by provider adapters and mapped to localized labels in the GUI.

### 3.6. Introduce a Consistent Delivery Result Model

- **Implementation status:** Implemented
- **Commit hash:** `c6649f7`

Replace overlapping boolean flags on `DeliveryResult` (`success`, `retryable`, `skipped`, `uncertain`) with an explicit `DeliveryOutcome` enum (`ACCEPTED`, `ALREADY_SATISFIED`, `TEMPORARILY_WITHHELD`, `PERMANENTLY_REJECTED`, `UNCERTAIN`, `CANCELLED`), keeping action-level outcomes (`ActionOutcome`) when sending both Goal and Message.

## 4. Performance and Efficiency

### 4.1. OpenCode Session Validation Unnecessarily Reads Unrelated Messages (P1)

- **File (at `0373ef6`):** `session_catalog.py:455-527`
- **Implementation status:** Implemented
- **Commit hash:** `4addea6`

Even when `_read_opencode_sessions()` is called for a single session ID, it queries all user messages across all sessions (`SELECT session_id, data FROM session_message WHERE type='user' ORDER BY time_created ASC`). Filter by `session_id=?` for single-session validation and batch or optimize full catalog discovery without altering indexes in OpenCode's own database.

### 4.2. Database Initialization Happens Repeatedly (P1)

- **File (at `0373ef6`):** `delivery_policy.py:55-83`, `followup_queue.py` (`_db()`)
- **Implementation status:** Implemented
- **Commit hash:** `59ad293` (init cache + `PRAGMA user_version` fast paths), `b8f4fcc` (unified `recharge.sqlite` fast path)

Constructing `UsageLedger` or calling `_db()` repeatedly runs `BEGIN IMMEDIATE`, `CREATE TABLE IF NOT EXISTS`, `PRAGMA table_info`, and `CREATE INDEX IF NOT EXISTS`, acquiring write locks even on read-oriented paths. Separate schema initialization/migration (using `PRAGMA user_version`) from normal query execution. See also [2026-12-11_delivery-ledger-initialization-contention.md](2026-12-11_delivery-ledger-initialization-contention.md).

### 4.3. Replace Per-Target Database Lookups with Bulk Snapshots (P2)

- **Files (at `0373ef6`):** `config.py:131-163`, `delivery_policy.py:30-40`, `followup_queue.py:879`
- **Implementation status:** Implemented
- **Commit hash:** `1623074`

Replace per-target lookup loops (`for target in targets: repository.get_state(target.key)`) with batched snapshot queries (`get_states(keys)`), covering one-use message tokens, follow-up counts, queued new-chat checkpoints, and allowances.

### 4.4. Remove Unnecessary Work from the GTK Main Thread (P1)

- **Files (at `0373ef6`):** `recipient_ui.py:610-652`, `target_ui.py:917-949`, `target_ui.py:1684-1708`
- **Implementation status:** Implemented
- **Commit hash:** `7cb8057`

Several GUI callbacks synchronously execute filesystem reads, SQLite queries, normalization, and saves. Move storage work to background workers (`StorageWorker`) publishing immutable GUI snapshots so SQLite lock waits cannot freeze GTK.

### 4.5. Reduce Polling Through Revision-Based Updates

- **Implementation status:** Implemented
- **Commit hash:** `70912b0` (`store_revisions` + `RevisionTracker` + tray IPC `PROTOCOL_VERSION=2`), `698df2f` (tray cached config reuse)

Current intervals include tray status (2 s), quota countdown (1 s), status refresh (15 s), default quota polling (30 s), and multi-provider watch aggregation (0.25 s). Previous idle-CPU optimizations documented in [2026-11-22_dashboard-idle-cpu.md](2026-11-22_dashboard-idle-cpu.md) lowered synthetic idle CPU from 69.84% to 1.78% (monitoring off) and 64.59% to 2.17% (monitoring on). Introduce monotonically increasing revisions (configuration, inventory, queue, allowance, activity) so unchanged state is not reloaded or rebuilt.

### 4.6. Use Bounded Concurrency for Independent Deliveries (P2)

- **Implementation status:** Implemented
- **Commit hash:** `301832d`

Within a single provider, targets run sequentially. Use bounded, capability-aware concurrency: global concurrency 1 for desktop focus/keyboard automation, 1 per chat/session, 2-4 initially for native IPC across independent chats, configurable conservative concurrency for headless delivery, parallel across independent providers, and 1 quota worker per profile.

### 4.7. Improve Caching of Provider Session Inventories

- **Implementation status:** Implemented
- **Commit hash:** `3845c53` (bounded thread-safe `OrderedDict` LRU eviction), `6731e40` (extracted into `catalog_cache.py`)

Keep Claude/Muse metadata caching and head/tail transcript reads, but replace wholesale cache clearing (`if len(_cache) > 10000: _cache.clear()`) with bounded LRU eviction and add incremental catalog cache helpers.

### 4.8. Make Timeout and Backoff Policies Consistent

- **Implementation status:** Implemented
- **Commit hash:** `0b1525c`

Centralize hard-coded timeouts into a typed `TimeoutPolicy(connection, initialization, admission, completion, verification, shutdown)` and `BackoffPolicy` distinguishing connection, initialization, admission, completion, verification, and shutdown timeouts as a project-wide contract.

## 5. Persistent Storage and Data Integrity

### 5.1. Consolidate Recharge-Owned State into SQLite

- **Implementation status:** Implemented
- **Commit hash:** `b8f4fcc`

Persistent state was split across `config.json`, `delivery.sqlite`, the follow-up SQLite DB, `new-chats.sqlite`, `pings.sqlite`, `projects.sqlite`, `watch-state-*.json`, terminal observations, session-run logs, and `tray.log`. Operations spanning stores (such as `queued_chats.py:65-72` writing SQLite then `config.json`) could not commit atomically. Consolidate Recharge-owned SQLite stores and watch checkpoints into a single WAL-mode `recharge.sqlite` database (`schema_migrations`, `activity`, `attempts`, `custom_once`, `followups`, `tasks`, `pings`, `workspaces`, `aliases`, `watch_state`, `quota_observations`) with idempotent migration from legacy files and JSON import/export for `config.json`.

### 5.2. Add Durable Idempotency Keys (P0/P1 architectural improvement)

- **Implementation status:** Implemented
- **Commit hash:** `007ca8f` (`IdempotencyStore` + schema migration `0003_idempotency_keys`), `0c5a68b` (callable signature compatibility fix)

Unify allowance reservation, one-use tokens, checkpoints, native queue IDs, and uncertain states under a durable pre-dispatch operation identity (`provider|profile|session|recovery-cycle|action/operation-uuid`). Reuse client request IDs where supported; preserve conservative uncertain-delivery handling where providers lack idempotency.

### 5.3. Add Controlled Retention Policies

- **Implementation status:** Implemented (backend `RetentionPolicy`, `inspect_storage()`, `apply_retention()`, and `storage` CLI subcommand; dedicated GUI storage-management dialog is tracked separately under 7.14)
- **Commit hash:** `ed2bd66`, `4562b86` (CLI routing via `app.COMMANDS`)

Add configurable retention beyond the 1,000-row activity cap: activity history (30 days or 10,000 events), native process logs (7 days), completed queue items (30 days), failed tasks (until acknowledged), uncertain deliveries (until explicitly resolved), quota history (90 days), and aggregated allowance totals preserved while policies remain active.

## 6. Reliability and Security

- **6.1. Fail-closed execution policy:** Centralize fail-closed checks (`evaluate_execution_gate()`) so automatic execution is withheld on unknown quota, unverified target identity, unreadable settings, profile mismatch, unresolved uncertain delivery, intentionally paused goal, active provider retry, changed project path, required native approval, global/per-provider pause, budgets, or power policy. — **Status:** Implemented (`a268403`).
- **6.2. Separate definitive rejection from uncertain acceptance:** Replace generic `except Exception` handling (147 occurrences at `0373ef6`) at execution boundaries with typed errors (`ProviderUnavailable`, `ProfileMismatch`, `SessionBusy`, `DefinitiveRejection`, `DeliveryUncertain`, `UnsupportedCapability`). — **Status:** Implemented (`188bff3`, `4e07893`).
- **6.3. Strengthen terminal-output parsing (`parser.py:10-29, 103-130`):** Prefer structured native events, provider-specific stopped signatures, and verified quota snapshots over generic substrings (`usage limit`, `rate limit`, `try again in`) that can appear in normal text. Add tests for split ANSI sequences, repeated banners, stale output, multiline responses, quoted errors, timezone transitions, and ordinary prose mentioning limits. — **Status:** Implemented (`86177b7`).
- **6.4. Preserve provider-native permission controls:** Retain explicit rejection/cancellation of interactive permission prompts (e.g., Antigravity ACP `session_delivery.py:480-491`) and exclusion of dangerous permission-bypass flags on Claude/Muse/Gemini resume, enforcing this in the shared adapter contract (`PermissionControlContract`). — **Status:** Implemented (`a2b00b5`).
- **6.5. Add privacy controls for prompt logging:** `activity.py` previously stored up to 16,000 characters per message without redaction. Add configurable logging levels (`Minimal`, `Standard`, `Full` opt-in), log rotation, credential redaction, and sanitized diagnostic exports (`diagnostics` CLI). — **Status:** Implemented (`30a5947`, `4562b86`).

## 7. GUI and UX Improvements

Retain GTK 3 rather than migrating frameworks. Prioritized additions and current implementation status:

| ID | Feature | Benefit | Priority | Implementation Status | Commit Hash(es) |
| --- | --- | --- | --- | --- | --- |
| 7.1 | Provider/profile selector | Clearly separate accounts and profiles | P1 | Not done | — |
| 7.2 | Upcoming operations timeline | Show planned operations, expected times, and conditions | P1 | Implemented | `8442c60` |
| 7.3 | Uncertain-delivery resolution panel | Inspect, acknowledge, reconcile, or retry | P1 | Not done | — |
| 7.4 | Dry-run mode | Verify intended actions without sending them | P1 | Not done | — |
| 7.5 | Pause all button | Immediately prevent new automatic deliveries | P1 | Implemented | `6aefed8`, `698df2f` |
| 7.6 | Per-provider pause | Stop one provider without affecting others | P1 | Implemented | `6aefed8`, `698df2f` |
| 7.7 | Queue cancellation status | Distinguish actual cancellation from local removal | P1 | Implemented | `6fc4bb8`, `37627a6` |
| 7.8 | Global execution history | Filter by project, provider, session, and action | P2 | Implemented | `9f4df8a` |
| 7.9 | Search and advanced filters | Handle hundreds of conversations | P2 | Not done | — |
| 7.10 | Target groups | Apply policies to several sessions at once | P2 | Not done | — |
| 7.11 | Saved recovery presets | Reuse common configurations | P2 | Not done | — |
| 7.12 | Command palette | Faster keyboard-oriented operation | P2 | Not done | — |
| 7.13 | Native notification actions | Open affected chat or pause monitoring | P2 | Not done | — |
| 7.14 | Storage management | Inspect and clear historical data in GUI | P2 | Not done (backend + CLI in `ed2bd66`) | — |
| 7.15 | Provider compatibility dashboard | Explain unsupported or changed provider features | P2 | Implemented | `8a4499e` |
| 7.16 | Windows dashboard parity | Bring Windows beyond tray and CLI | P2 | Not done | — |

## 8. New Features Worth Implementing

- **8.1. Advanced quota and delivery budgets:** Per-reset, daily, weekly, and per-project allowances, quota reserve thresholds, active/quiet hours, max concurrency, max retries, and target priority (distinguishing message budgets from token estimates). — **Status:** Implemented (`5ac3eb8`).
- **8.2. Task dependencies and conditional workflows:** Extend the follow-up queue with verifiable step dependencies (predecessor completion, exit status, native task completion, structured JSON results) with cycle detection. — **Status:** Implemented (`6079199`).
- **8.3. Cross-provider workflows:** Scheduled coordination across providers with explicit authorization, verified project identity, and budgets. — **Status:** Not done (`—`).
- **8.4. Webhooks and local automation API:** Local Unix-socket REST endpoints (`/providers`, `/sessions`, `/quota`, `/tasks`, `/monitoring/pause`, `/monitoring/resume`, `/tasks/{id}/cancel`) with no unauthenticated network listener. — **Status:** Not done (`—`).
- **8.5. Power management integration:** Suspend/resume awareness, clock-change recalculation, network reconnection, optional suspend inhibitor, graceful shutdown persistence, and battery policy, using monotonic clocks for durations and UTC for persisted schedules. — **Status:** Implemented (`7892538`).

## 9. Testing and Development Infrastructure

### 9.1. Review Test Run Summary (at `0373ef6`)

- **Implementation status:** Implemented (timing/subprocess tests investigated, hardened, and stress-tested 10/10 runs with 0 flakes)
- **Commit hash:** `6fe50eb`

In an environment running Python 3.13 without `pystray`, GTK bindings, or installed distribution metadata (excluding 4 uncollectible tray modules): 1,220 passed, 42 failed (38 missing tray dependencies, 2 missing package metadata, 2 timing/subprocess failures), 144 skipped in 112.87 s. Focused core suite: 151 passed, 0 failed in 2.35 s.

Two isolated failures warranted investigation and hardening:

- `test_delivery_requires_native_prompt_acceptance[failed-claude]` (expected definitive failure, got uncertain delivery) — fixed in `6fe50eb` (tightened `_wait_acceptance` poll granularity, atomic readiness sync, cold-start-safe timeout, subprocess cleanup).
- `test_quiet_quota_server_times_out_and_is_killed` (missing expected PID file from subprocess fixture) — fixed in `6fe50eb` (`sys.executable` shebang, atomic fsync+replace `pidfile`, readiness wait before timeout window, hardened `quota.py` stream/process cleanup).

### 9.2–9.6. Recommended Quality Infrastructure

- **9.2. Static analysis:** Progressively adopt Ruff, Pyright/mypy (starting with core domain types), Coverage.py, Hypothesis, Bandit, `pip-audit`, Radon, and `pytest-xdist`. — **Status:** Implemented (`d6827d6`: `pyproject.toml` tool sections + `quality` extra + zero-dependency AST checker `scripts/check_quality.py` + CI step; external binaries not installed in offline sandbox).
- **9.3. Provider contract tests:** Shared capability-driven suite testing unavailability, invalid session/profile rejection, accepted/rejected/uncertain delivery, manual cancellation, concurrency locking, schema change reporting, native queue deletion, and permission controls. — **Status:** Implemented (`73a9cd9`).
- **9.4. Property-based state-machine tests:** Hypothesis invariants for uncertain retries, one-use consumption, disabled targets, checkpoint isolation, allowance ceilings, queue ordering, and native queue tracking. — **Status:** Implemented (`9f8b669`).
- **9.5. Crash-recovery fault injection:** Inject faults before/after DB claim, before/after native request/acknowledgement, during new-chat creation, during config updates, and during monitor restarts. — **Status:** Implemented (`c70d3a6`).
- **9.6. Automated performance regression benchmarks:** Reproducible benchmarks covering OpenCode single-session validation, SQLite repeated init/read, 200-target normalization, large-prompt tray status IPC, 1,000-session inventory cache, and 100-item follow-up queue overhead (`scripts/benchmark_perf.py --check`). — **Status:** Implemented (`c177215`, `b8f4fcc`).

## 10. Packaging and Distribution

Retain existing distribution formats and strengthen release reliability:

| ID | Packaging Item | Priority | Implementation Status | Commit Hash(es) |
| --- | --- | --- | --- | --- |
| 10.1 | Signed release checksums | P1 | Not done | — |
| 10.2 | SBOM generation | P1 | Not done | — |
| 10.3 | Reproducible build lockfiles | P1 | Not done | — |
| 10.4 | Automated package install smoke tests | P1 | Not done | — |
| 10.5 | Package-level upgrade migration tests | P1 | Not done (SQLite schema migration unit tests in `b8f4fcc`) | — |
| 10.6 | Python 3.13+ CI | P2 | Not done | — |
| 10.7 | ARM64 builds | P2 | Not done | — |
| 10.8 | Flathub publication with minimized/documented Flatpak host permissions | P2 | Not done | — |
| 10.9 | RPM packages | P3 | Not done | — |

## 11. Proposed Target Project Structure

Gradually evolve toward clean layering (`app.py`, `cli/`, `domain/`, `providers/`, `scheduler/`, `storage/`, `transports/`, `desktop/`, `service/`, `ui/`, `tray/`) with strict dependency direction:

```text
GTK GUI / Tray / CLI / Local API
                |
        Application service
                |
            Scheduler
           /         \
      Domain        Provider adapters
        |                  |
    Repositories       Transports
```

The scheduler must not depend on GTK, tray, or specific provider names; provider adapters must not depend on GUI widgets; repositories must not initiate provider operations. Core `domain/`, `storage/`, `scheduler/`, and `provider_registry.py` packages have been established along this layering (`12d9188`, `a2b00b5`, `b8f4fcc`, `62c2260`).

## 12. Recommended Implementation Roadmap

Divide work into independently reviewable commits/PRs against `master`:

| Order | Task | Priority | Relative effort | Implementation Status | Commit Hash(es) |
| --- | --- | --- | --- | --- | --- |
| 1 | Correct Codex profile-specific quota verification | P0 | Medium | Implemented | `dfe8431` |
| 2 | Fix misleading native queue deletion | P0 | Small | Implemented | `37627a6`, `6fc4bb8` |
| 3 | Protect local configuration and database permissions | P1 | Small | Implemented (Linux verified) | `37f75f3`, `b8f4fcc` |
| 4 | Fix oversized tray IPC responses | P1 | Small | Implemented | `1c4dd34`, `70912b0`, `698df2f` |
| 5 | Prevent concurrent configuration lost updates | P1 | Medium | Implemented | `282d142` |
| 6 | Introduce typed process and worker ownership | P1 | Small | Implemented | `921df07` |
| 7 | Fix stale target fallback and terminal cancellation | P1 | Medium | Implemented | `01c6a59`, `bff7bfc` |
| 8 | Introduce provider capability registry | P1 | Medium | Implemented | `a2b00b5`, `73a9cd9` |
| 9 | Add provider contract tests | P1 | Medium | Implemented | `73a9cd9` |
| 10 | Introduce explicit delivery outcomes | P1 | Medium | Implemented | `c6649f7` |
| 11 | Optimize OpenCode catalog queries | P1 | Small | Implemented | `4addea6` |
| 12 | Eliminate repeated database initialization | P1 | Medium | Implemented | `59ad293`, `b8f4fcc` |
| 13 | Move synchronous database operations out of GTK callbacks | P1 | Medium | Implemented | `7cb8057` |
| 14 | Implement independent profile-scoped recovery checkpoints | P1 | Medium | Implemented | `9be7093`, `b8f4fcc` |
| 15 | Extract provider-specific delivery adapters | P1 | Large | Implemented | `a2b00b5`, `6731e40` |
| 16 | Separate session identity, state, and preferences | P1 | Large | Implemented | `93b0976` |
| 17 | Consolidate scheduling state and operations | P1 | Large | Implemented | `62c2260`, `a268403` |
| 18 | Incrementally consolidate persistent storage | P2 | Large | Implemented | `b8f4fcc`, `007ca8f`, `ed2bd66` |
| 19 | Refactor dashboard and recipient components | P2 | Large | Implemented | `5ddf86b` |
| 20 | Add performance regression benchmarks | P2 | Medium | Implemented | `c177215`, `b8f4fcc` |
| 21 | Introduce scheduler timeline and advanced budgets | P2 | Medium | Implemented | `8442c60`, `5ac3eb8` |
| 22 | Implement task dependencies and conditional execution | P2 | Large | Implemented | `6079199` |
| 23 | Add documented local automation API | P2 | Medium | Not done | — |
| 24 | Add cross-provider workflows | P3 | Large | Not done | — |

## 13. Improvements to Avoid

All items below are **Rejected (do not implement)** unless explicitly overridden by future project direction:

| Proposed change | Reason to avoid | Status |
| --- | --- | --- |
| Complete rewrite in Rust, Go, or C++ | Current bottlenecks are primarily architectural and I/O-related | Rejected |
| Replacing GTK immediately | High migration cost with limited benefit to core functionality | Rejected |
| Converting everything to `asyncio` | Unnecessary complexity when native APIs, threads, and subprocesses already work | Rejected |
| Introducing Redis or an external database server | Excessive for a local desktop application | Rejected |
| Building a general-purpose plugin marketplace | Premature before provider contracts stabilize | Rejected |
| Increasing polling frequency | More overhead without necessarily improving reliability | Rejected |
| Unlimited parallel delivery | Session conflicts, resource contention, and unpredictable provider behavior | Rejected |
| Removing uncertain-delivery safeguards | Risks repeating instructions | Rejected |
| Aggressively consolidating similar provider code | Provider differences sometimes require genuinely distinct implementations | Rejected |
| Optimizing code solely to reduce line count | Correctness and separation of responsibilities matter more | Rejected |

## 14. Key Conclusions and Highest-Value Investments

Strongest existing assets: extensive tests, thorough investigation documentation, conservative uncertain-delivery handling, multi-provider breadth, and desktop integration. Main weakness at `0373ef6`: new functionality outpaced the underlying domain and scheduling architecture.

| Rank | Investment | Principal benefit | Implementation Status | Commit Hash(es) |
| --- | --- | --- | --- | --- |
| 1 | Correctness and idempotent delivery accounting | Prevent unintended or duplicate operations | Implemented | `dfe8431`, `37627a6`, `007ca8f`, `a268403` |
| 2 | Provider adapter architecture | Make integrations easier to maintain and extend | Implemented | `a2b00b5`, `73a9cd9` |
| 3 | Unified transactional task storage | Improve concurrency and crash recovery | Implemented | `b8f4fcc`, `ed2bd66`, `1b6ff2d` |
| 4 | Common scheduler with explicit task states | Simplify recovery, retries, and advanced workflows | Implemented | `62c2260`, `5ac3eb8`, `6079199` |
| 5 | Event-driven dashboard updates | Improve responsiveness and reduce idle resource consumption | Implemented | `70912b0`, `7cb8057`, `698df2f` |
