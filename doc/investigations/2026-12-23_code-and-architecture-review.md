# Recharge AI-task — Code and Architecture Review

- **Reviewed version:** `1.2`, `master` branch snapshot, commit `0373ef600e9ad1e884167a2766d0ad0c211ab83f`, dated `2026-12-20`.
- **Document recorded:** `2026-12-23` (permanent record of the independent review covering application architecture, provider integrations, recovery algorithms, persistent storage, GTK interface, terminal wrappers, concurrency, error handling, security, documentation, packaging, and automated tests).
- **Scope limitations:** Based on commit `0373ef600e9ad1e884167a2766d0ad0c211ab83f`, not a separately fetched GitHub version. Does not include live deliveries against actual AI provider accounts, native Windows testing, a complete GTK integration run, or fresh CPU/memory profiling. Independently reproduced issues and source-level findings are distinguished throughout.

## 1. Overall Assessment

The project has grown beyond a quota-recovery utility into a **multi-provider AI task scheduler and orchestration application**. Its architecture has not fully caught up with that evolution.

| Metric | Current state |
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

### Qualitative Assessment by Area

These ratings are qualitative assessments based on source inspection, not formal benchmark scores.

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

Configuration saves are atomic via temporary file plus `os.replace()`, which prevents partial JSON writes but does not prevent lost updates. Two independent `AppConfig.load()` instances modifying separate fields (`autostart = True` and `poll_seconds = 60`) and saving sequentially caused the second writer to overwrite `autostart` back to `False`.

**Recommended fix:** Short-term, introduce a process-safe lock around the complete read-modify-write transaction and targeted field updates (`settings.update(...)`). Long-term, migrate mutable settings and target preferences into a transactional SQLite repository.

### 2.4. Recovery History Changes Identity When Providers or Profiles Are Added

- **Priority:** P1 — underlying behavior reproduced
- **Files (at `0373ef6`):** `watch_state.py:12-25`, `tray.py:174-177`, `watch.py:569-645`

The recovery checkpoint filename depends on the combined set of monitored provider profiles. Adding or removing a profile changes the checkpoint filename, causing Recharge to load a different checkpoint and lose continuity with active recovery state (forgotten quota observations, lost recovery progress, skipped work, or repeated attempts).

**Recommended fix:** Key watch state checkpoints independently per `(provider, profile)` so changing one provider or profile does not alter another's checkpoint identity.

### 2.5. Tray Communication Fails with Sufficiently Large Messages

- **Priority:** P1 — reproduced
- **Files (at `0373ef6`):** `tray_control.py:14`, `tray_control.py:17-25`, `tray_control.py:43-59`, `tray.py:510-518`

`tray_control.py` caps IPC messages at `MAX_MESSAGE = 65536`, while the tray returns complete watch settings including the default message and every custom message. Supplying a 70,000-character custom prompt reproduced `RuntimeError: Invalid tray control response`. Multiple moderately sized custom messages can hit the same cap.

**Recommended fix:** Do not merely raise the limit. Return compact revision-based status metadata (`protocol_version`, `settings_revision`, `applied_revision`, `monitoring`, `providers`) instead of sending every prompt back every two seconds.

### 2.6. Local Databases Containing Prompts Have Overly Permissive Filesystem Permissions

- **Priority:** P1 — reproduced on Linux
- **Files (at `0373ef6`):** `config.py:23-28`, `activity.py:12-38`, `delivery_policy.py:55-83`, `followup_queue.py:117`, `queued_chats.py:15-18`

| File or directory | Actual permissions | Recommended |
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

The wrapper installs an input proxy on `stdin` for `("claude", "muse", "gemini", "antigravity", "opencode")`, excluding `codex`, and `wait_for_quota_recovery()` does not receive the `user_input` cancellation event. Manually typing into Codex while waiting can fail to cancel pending automatic continuation.

**Recommended fix:** Make manual-input cancellation a shared feature for all terminal providers, including Codex, and pass `user_input` into `wait_for_quota_recovery()`.

### 2.8. Queue Ownership Relies on Process IDs

- **Priority:** P1
- **Files (at `0373ef6`):** `delivery_policy.py:168-187`, `followup_queue.py:161-174`, `queued_chats.py:86-90`

Several recovery paths check whether an interrupted operation is still owned by a live process using only its PID. Because operating systems reuse PIDs, an unrelated process can inherit a dead PID and prevent stale-claim recovery.

**Recommended fix:** Use `psutil` (already a dependency) to pair PID with process creation time (`ProcessIdentity(pid, created_at)`) and optionally a process/worker UUID.

### 2.9. Monitoring Can Fall Back to Stale Target Selections

- **Priority:** P1
- **File (at `0373ef6`):** `watch.py:460-474`

`live_targets = tuple(config.settings_provider().monitored_targets(config.provider)) or targets` causes both an empty live target list and a settings-read exception to fall back to cached `targets`.

**Recommended fix:** Separate display fallback from execution safety. If live settings show zero selected targets, process zero targets. If live settings cannot be read, withhold automatic execution rather than acting on stale selections.

### 2.10. Queued New-Chat Grace Period Is Measured from Worker Startup

- **Priority:** P1
- **File (at `0373ef6`):** `watch.py:89-185`

For Gemini and OpenCode, queued new chats check `now - started_at >= config.grace_seconds` using the monitoring worker's start time rather than the task's own persisted timestamp, making eligibility sensitive to worker restarts.

**Recommended fix:** Persist per-task scheduling timestamps (`queued_at`, `eligible_at`, `next_attempt_at`, `started_at`) so eligibility does not depend on worker start time.

### 2.11. OpenCode and Gemini Retry Scheduling Is Insufficiently Expressive

- **Priority:** P1
- **File (at `0373ef6`):** `watch.py:193-229`

Providers without shared quota data track recovery attempts primarily via `fingerprint = fresh.last_active_at`, conflating session activity, quota failure identity, retry history, and allowance skips.

**Recommended fix:** Persist a durable retry record tracking failure identifier, failure category (quota, rate limit, network, auth), attempt count, next attempt backoff, provider retry hint, last outcome, and task eligibility.

## 3. Architectural Refactoring

### 3.1. Introduce a Proper Provider Adapter Architecture (P1 — highest-value architectural improvement)

Provider-specific branches (`if provider == "codex": ... elif provider == "claude": ...`) are distributed across 14 modules (`config.py`, `providers.py`, `watch.py`, `wrapper.py`, `session_catalog.py`, `session_delivery.py`, `new_chat.py`, `queued_chats.py`, `target_delivery.py`, `followup_queue.py`, `target_ui.py`, `recipient_ui.py`, `cli.py`, `tray.py`). Introduce a `ProviderAdapter` protocol with explicit `ProviderCapabilities` (`shared_quota`, `native_goals`, `native_queue`, `native_queue_cancellation`, `headless_delivery`, `desktop_delivery`, `terminal_wrapper`, `multiple_profiles`) registered in a central `PROVIDERS` registry so GUI and scheduler query capabilities instead of hard-coding provider names.

### 3.2. Separate Session Identity, Observed State, and User Preferences (P1)

`Target` (`targets.py:22-80`) combines permanent chat identity, provider/profile identity, runtime process/IPC metadata, project metadata, observed task/goal statuses, custom messages, delivery limits, new-chat instructions, and tracking identity. Split into `SessionIdentity`, `SessionSnapshot`, and `RecoveryPolicy` so runtime state refreshes do not reconstruct or persist user preferences.

### 3.3. Break Up the Largest Modules by Responsibility

Five modules account for roughly 32% of application code: `recipient_ui.py` (1,839 lines), `target_ui.py` (1,829 lines), `session_delivery.py` (1,288 lines), `followup_queue.py` (924 lines), and `session_catalog.py` (923 lines). Large functions include `TargetPicker.__init__()` (421), `RecipientPanel.__init__()` (375), `run_desktop_watch()` (330), `_continue_antigravity_acp()` (252), recipient `render()` (243), `run_wrapper()` (226), `load_projects()` (226), and `_render_followup_editor()` (187). Extract independently testable responsibilities rather than splitting arbitrarily.

### 3.4. Unify Recovery, Follow-Up, and New-Chat Scheduling

Unify overlapping concepts across `watch.py`, `queued_chats.py`, `followup_queue.py`, `wrapper.py`, `target_delivery.py`, and `delivery_policy.py` under a common task model (`SEND_MESSAGE`, `RESUME_GOAL`, `CREATE_CHAT`, `PUSH_NATIVE_QUEUE`) moving through explicit lifecycle states: `QUEUED` -> `WAITING_FOR_CONDITIONS` -> `READY` -> `CLAIMED` -> `DISPATCHED` -> `ACCEPTED` / `REJECTED` / `UNCERTAIN`.

### 3.5. Replace String-Based Internal Statuses with Enums

Replace business-logic comparisons against display strings (`"Running"`, `"Waiting for approval"`, `"Unavailable"`, `"Stopped by quota"`, `"Saved"`, `"Idle"`) with internal enums (e.g., `TaskStatus`) normalized by provider adapters and mapped to localized labels in the GUI.

### 3.6. Introduce a Consistent Delivery Result Model

Replace overlapping boolean flags on `DeliveryResult` (`success`, `retryable`, `skipped`, `uncertain`) with an explicit `DeliveryOutcome` enum (`ACCEPTED`, `ALREADY_SATISFIED`, `TEMPORARILY_WITHHELD`, `PERMANENTLY_REJECTED`, `UNCERTAIN`, `CANCELLED`), keeping action-level outcomes when sending both Goal and Message.

## 4. Performance and Efficiency

### 4.1. OpenCode Session Validation Unnecessarily Reads Unrelated Messages (P1)

- **File (at `0373ef6`):** `session_catalog.py:455-527`

Even when `_read_opencode_sessions()` is called for a single session ID, it queries all user messages across all sessions (`SELECT session_id, data FROM session_message WHERE type='user' ORDER BY time_created ASC`). Filter by `session_id=?` for single-session validation and batch or optimize full catalog discovery without altering indexes in OpenCode's own database.

### 4.2. Database Initialization Happens Repeatedly (P1)

- **File (at `0373ef6`):** `delivery_policy.py:55-83`, `followup_queue.py` (`_db()`)

Constructing `UsageLedger` or calling `_db()` repeatedly runs `BEGIN IMMEDIATE`, `CREATE TABLE IF NOT EXISTS`, `PRAGMA table_info`, and `CREATE INDEX IF NOT EXISTS`, acquiring write locks even on read-oriented paths. Separate schema initialization/migration (using `PRAGMA user_version`) from normal query execution. See also [2026-12-11_delivery-ledger-initialization-contention.md](2026-12-11_delivery-ledger-initialization-contention.md).

### 4.3. Replace Per-Target Database Lookups with Bulk Snapshots (P2)

- **Files (at `0373ef6`):** `config.py:131-163`, `delivery_policy.py:30-40`, `followup_queue.py:879`

Replace per-target lookup loops (`for target in targets: repository.get_state(target.key)`) with batched snapshot queries (`get_states(keys)`), covering one-use message tokens, follow-up counts, queued new-chat checkpoints, and allowances.

### 4.4. Remove Unnecessary Work from the GTK Main Thread (P1)

- **Files (at `0373ef6`):** `recipient_ui.py:610-652`, `target_ui.py:917-949`, `target_ui.py:1684-1708`

Several GUI callbacks synchronously execute filesystem reads, SQLite queries, normalization, and saves. Move storage work to background workers publishing immutable GUI snapshots so SQLite lock waits cannot freeze GTK.

### 4.5. Reduce Polling Through Revision-Based Updates

Current intervals include tray status (2 s), quota countdown (1 s), status refresh (15 s), default quota polling (30 s), and multi-provider watch aggregation (0.25 s). Previous idle-CPU optimizations documented in [2026-11-22_dashboard-idle-cpu.md](2026-11-22_dashboard-idle-cpu.md) lowered synthetic idle CPU from 69.84% to 1.78% (monitoring off) and 64.59% to 2.17% (monitoring on). Introduce monotonically increasing revisions (configuration, inventory, queue, allowance) so unchanged state is not reloaded or rebuilt.

### 4.6. Use Bounded Concurrency for Independent Deliveries (P2)

Within a single provider, targets run sequentially. Use bounded, capability-aware concurrency: global concurrency 1 for desktop focus/keyboard automation, 1 per chat/session, 2-4 initially for native IPC across independent chats, configurable conservative concurrency for headless delivery, parallel across independent providers, and 1 quota worker per profile.

### 4.7. Improve Caching of Provider Session Inventories

Keep Claude/Muse metadata caching and head/tail transcript reads, but replace wholesale cache clearing (`if len(_cache) > 10000: _cache.clear()`) with bounded LRU eviction and add incremental catalog caches for other providers.

### 4.8. Make Timeout and Backoff Policies Consistent

Centralize hard-coded timeouts into a typed `TimeoutPolicy(connection, initialization, admission, verification, shutdown)` distinguishing connection, initialization, admission, completion, and verification timeouts as a project-wide contract.

## 5. Persistent Storage and Data Integrity

### 5.1. Consolidate Recharge-Owned State into SQLite

Persistent state is split across `config.json`, `delivery.sqlite`, the follow-up SQLite DB, `new-chats.sqlite`, `watch-state-*.json`, terminal observations, session-run logs, and `tray.log`. Operations spanning stores (such as `queued_chats.py:65-72` writing SQLite then `config.json`) cannot commit atomically. Gradually migrate Recharge-owned state into a single WAL-mode `recharge.sqlite` database (`settings`, `provider_profiles`, `sessions`, `recovery_policies`, `tasks`, `delivery_attempts`, `quota_observations`, `watch_state`, `activity`, `schema_migrations`), keeping JSON for import/export.

### 5.2. Add Durable Idempotency Keys (P0/P1 architectural improvement)

Unify allowance reservation, one-use tokens, checkpoints, native queue IDs, and uncertain states under a durable pre-dispatch operation identity (`provider-profile / session / recovery-cycle / action / operation-uuid`). Reuse client request IDs where supported; preserve conservative uncertain-delivery handling where providers lack idempotency.

### 5.3. Add Controlled Retention Policies

Add configurable retention beyond the 1,000-row activity cap: activity history (30 days or 10,000 events), native process logs (7 days), completed queue items (30 days), failed tasks (until acknowledged), uncertain deliveries (until explicitly resolved), quota history (90 days), and aggregated allowance totals preserved while policies remain active. Provide a storage-management UI for inspection and cleanup.

## 6. Reliability and Security

- **6.1. Fail-closed execution policy:** Centralize fail-closed checks so automatic execution is withheld on unknown quota, unverified target identity, unreadable settings, profile mismatch, unresolved uncertain delivery, intentionally paused goal, active provider retry, changed project path, or required native approval.
- **6.2. Separate definitive rejection from uncertain acceptance:** Replace generic `except Exception` handling (147 occurrences) at execution boundaries with typed errors (`ProviderUnavailable`, `ProfileMismatch`, `SessionBusy`, `DefinitiveRejection`, `DeliveryUncertain`, `UnsupportedCapability`).
- **6.3. Strengthen terminal-output parsing (`parser.py:10-29, 103-130`):** Prefer structured native events, provider-specific stopped signatures, and verified quota snapshots over generic substrings (`usage limit`, `rate limit`, `try again in`) that can appear in normal text. Add tests for split ANSI sequences, repeated banners, stale output, multiline responses, quoted errors, timezone transitions, and ordinary prose mentioning limits.
- **6.4. Preserve provider-native permission controls:** Retain explicit rejection/cancellation of interactive permission prompts (e.g., Antigravity ACP `session_delivery.py:480-491`) and exclusion of dangerous permission-bypass flags on Claude/Muse resume, enforcing this in the shared adapter contract.
- **6.5. Add privacy controls for prompt logging:** `activity.py` stores up to 16,000 characters per message. Add configurable logging levels (`Minimal`, `Standard`, `Full` opt-in), log rotation, credential redaction, and sanitized diagnostic exports.

## 7. GUI and UX Improvements

Retain GTK 3 rather than migrating frameworks. Prioritized additions:

| Feature | Benefit | Priority |
| --- | --- | --- |
| Provider/profile selector | Clearly separate accounts and profiles | P1 |
| Upcoming operations timeline | Show planned operations, expected times, and conditions | P1 |
| Uncertain-delivery resolution panel | Inspect, acknowledge, reconcile, or retry | P1 |
| Dry-run mode | Verify intended actions without sending them | P1 |
| Pause all button | Immediately prevent new automatic deliveries | P1 |
| Per-provider pause | Stop one provider without affecting others | P1 |
| Queue cancellation status | Distinguish actual cancellation from local removal | P1 |
| Global execution history | Filter by project, provider, session, and action | P2 |
| Search and advanced filters | Handle hundreds of conversations | P2 |
| Target groups | Apply policies to several sessions at once | P2 |
| Saved recovery presets | Reuse common configurations | P2 |
| Command palette | Faster keyboard-oriented operation | P2 |
| Native notification actions | Open affected chat or pause monitoring | P2 |
| Storage management | Inspect and clear historical data | P2 |
| Provider compatibility dashboard | Explain unsupported or changed provider features | P2 |
| Windows dashboard parity | Bring Windows beyond tray and CLI | P2 |

## 8. New Features Worth Implementing

- **8.1. Advanced quota and delivery budgets:** Per-reset, daily, weekly, and per-project allowances, quota reserve thresholds, active/quiet hours, max concurrency, max retries, and target priority (distinguishing message budgets from token estimates).
- **8.2. Task dependencies and conditional workflows:** Extend the follow-up queue with verifiable step dependencies (exit status, native task completion, structured results).
- **8.3. Cross-provider workflows:** Scheduled coordination across providers with explicit authorization, verified project identity, and budgets.
- **8.4. Webhooks and local automation API:** Local Unix-socket REST endpoints (`/providers`, `/sessions`, `/quota`, `/tasks`, `/monitoring/pause`, `/monitoring/resume`, `/tasks/{id}/cancel`) with no unauthenticated network listener.
- **8.5. Power management integration:** Suspend/resume awareness, clock-change recalculation, network reconnection, optional suspend inhibitor, graceful shutdown persistence, and battery policy, using monotonic clocks for durations and UTC for persisted schedules.

## 9. Testing and Development Infrastructure

### 9.1. Review Test Run Summary (at `0373ef6`)

In an environment running Python 3.13 without `pystray`, GTK bindings, or installed distribution metadata (excluding 4 uncollectible tray modules): 1,220 passed, 42 failed (38 missing tray dependencies, 2 missing package metadata, 2 timing/subprocess failures), 144 skipped in 112.87 s. Focused core suite: 151 passed, 0 failed in 2.35 s.

Two isolated failures warrant investigation:

- `test_delivery_requires_native_prompt_acceptance[failed-claude]` (expected definitive failure, got uncertain delivery).
- `test_quiet_quota_server_times_out_and_is_killed` (missing expected PID file from subprocess fixture).

### 9.2–9.6. Recommended Quality Infrastructure

- **9.2. Static analysis:** Progressively adopt Ruff, Pyright/mypy (starting with core domain types), Coverage.py, Hypothesis, Bandit, `pip-audit`, Radon, and `pytest-xdist`.
- **9.3. Provider contract tests:** Shared capability-driven suite testing unavailability, invalid session/profile rejection, accepted/rejected/uncertain delivery, manual cancellation, concurrency locking, schema change reporting, and native queue deletion.
- **9.4. Property-based state-machine tests:** Hypothesis invariants for uncertain retries, one-use consumption, disabled targets, checkpoint isolation, allowance ceilings, queue ordering, and native queue tracking.
- **9.5. Crash-recovery fault injection:** Inject faults before/after DB claim, before/after native request/acknowledgement, during new-chat creation, during config updates, and during monitor restarts.
- **9.6. Automated performance regression benchmarks:** Reproducible benchmarks for 200-chat dashboard idle CPU (<1% core), tray idle CPU (<0.5% core), GUI callback duration (<50 ms), 1,000-chat inventory refresh (<100 ms unchanged local processing), 10,000-chat peak memory, 100,000-message provider validation latency, 100 queued operations scheduling overhead, 6-provider idle overhead, DB contention responsiveness, monitor stop response (<250 ms), and repeated restart leak checks.

## 10. Packaging and Distribution

Retain existing distribution formats and strengthen release reliability: signed release checksums (P1), SBOM (P1), reproducible build lockfiles (P1), automated package install smoke tests (P1), upgrade migration tests (P1), Python 3.13+ CI (P2), ARM64 builds (P2), Flathub publication with minimized/documented Flatpak host permissions (P2), and RPM packages (P3).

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

The scheduler must not depend on GTK, tray, or specific provider names; provider adapters must not depend on GUI widgets; repositories must not initiate provider operations.

## 12. Recommended Implementation Roadmap

Divide work into independently reviewable commits/PRs against `master`:

| Order | Task | Priority | Relative effort |
| --- | --- | --- | --- |
| 1 | Correct Codex profile-specific quota verification | P0 | Medium |
| 2 | Fix misleading native queue deletion | P0 | Small |
| 3 | Protect local configuration and database permissions | P1 | Small |
| 4 | Fix oversized tray IPC responses | P1 | Small |
| 5 | Prevent concurrent configuration lost updates | P1 | Medium |
| 6 | Introduce typed process and worker ownership | P1 | Small |
| 7 | Fix stale target fallback and terminal cancellation | P1 | Medium |
| 8 | Introduce provider capability registry | P1 | Medium |
| 9 | Add provider contract tests | P1 | Medium |
| 10 | Introduce explicit delivery outcomes | P1 | Medium |
| 11 | Optimize OpenCode catalog queries | P1 | Small |
| 12 | Eliminate repeated database initialization | P1 | Medium |
| 13 | Move synchronous database operations out of GTK callbacks | P1 | Medium |
| 14 | Implement independent profile-scoped recovery checkpoints | P1 | Medium |
| 15 | Extract provider-specific delivery adapters | P1 | Large |
| 16 | Separate session identity, state, and preferences | P1 | Large |
| 17 | Consolidate scheduling state and operations | P1 | Large |
| 18 | Incrementally consolidate persistent storage | P2 | Large |
| 19 | Refactor dashboard and recipient components | P2 | Large |
| 20 | Add performance regression benchmarks | P2 | Medium |
| 21 | Introduce scheduler timeline and advanced budgets | P2 | Medium |
| 22 | Implement task dependencies and conditional execution | P2 | Large |
| 23 | Add documented local automation API | P2 | Medium |
| 24 | Add cross-provider workflows | P3 | Large |

## 13. Improvements to Avoid

| Proposed change | Reason to avoid |
| --- | --- |
| Complete rewrite in Rust, Go, or C++ | Current bottlenecks are primarily architectural and I/O-related |
| Replacing GTK immediately | High migration cost with limited benefit to core functionality |
| Converting everything to `asyncio` | Unnecessary complexity when native APIs, threads, and subprocesses already work |
| Introducing Redis or an external database server | Excessive for a local desktop application |
| Building a general-purpose plugin marketplace | Premature before provider contracts stabilize |
| Increasing polling frequency | More overhead without necessarily improving reliability |
| Unlimited parallel delivery | Session conflicts, resource contention, and unpredictable provider behavior |
| Removing uncertain-delivery safeguards | Risks repeating instructions |
| Aggressively consolidating similar provider code | Provider differences sometimes require genuinely distinct implementations |
| Optimizing code solely to reduce line count | Correctness and separation of responsibilities matter more |

## 14. Key Conclusions and Highest-Value Investments

Strongest existing assets: extensive tests, thorough investigation documentation, conservative uncertain-delivery handling, multi-provider breadth, and desktop integration. Main weakness: new functionality outpaced the underlying domain and scheduling architecture.

| Rank | Investment | Principal benefit |
| --- | --- | --- |
| 1 | Correctness and idempotent delivery accounting | Prevent unintended or duplicate operations |
| 2 | Provider adapter architecture | Make integrations easier to maintain and extend |
| 3 | Unified transactional task storage | Improve concurrency and crash recovery |
| 4 | Common scheduler with explicit task states | Simplify recovery, retries, and advanced workflows |
| 5 | Event-driven dashboard updates | Improve responsiveness and reduce idle resource consumption |
