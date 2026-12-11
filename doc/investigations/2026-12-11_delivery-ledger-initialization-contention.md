# Delivery ledger initialization under contention

## Observed failure and limits

While verifying the [provider-button fixture correction](2026-12-11_provider-button-layout-synchronization.md), first-attempt [Windows/Python 3.12 CI](https://github.com/mikkovedru/recharge-ai-task/actions/runs/48843813610/job/150190618751) failed `test_independent_processes_reserve_custom_once`. One sender returned `Cannot read delivery allowances: database is locked`. The independent Release Windows job passed the same source. The failed run was not rerun.

This error path comes from constructing `UsageLedger` before dispatch, not from a confirmed provider send. The log does not identify the exact SQL statement, lock holder, extended SQLite code or wait duration. A simple local probe could initialize an already current schema while another connection held a reserved write lock; that probe did not reproduce the Windows failure. The evidence does not establish a Windows-specific SQLite defect or prove that a two-second timeout simply expired.

## Storage contract and correction

`UsageLedger` and `ActivityLog` share `delivery.sqlite`. Each ledger constructor previously ran several schema statements independently, including an inspect-then-add migration for `owner_pid`. Initialization could propagate a transient busy error, and concurrent legacy migrations were not serialized across inspection and alteration. SQLite documents that a [busy handler can be bypassed to avoid deadlock](https://www.sqlite.org/c3ref/busy_handler.html); a connection timeout alone is not a guarantee against immediate busy errors. Its [transaction contract](https://www.sqlite.org/lang_transaction.html) distinguishes an immediate writer transaction from a later read-to-write upgrade.

[Ledger initialization](../../recharge_ai_task/delivery_policy.py) now obtains `BEGIN IMMEDIATE` before inspecting or changing the schema. The schema check, migration, index and custom-once table creation form one transaction. Competing initializers serialize, and an unsuccessful transaction rolls back before the connection closes.

Only initialization retries transient `SQLITE_BUSY` errors. Each attempt uses a new connection after the previous one has rolled back and closed. Retries have a five-second cutoff, a short backoff and native busy timeouts capped at two seconds and the remaining window when each connection opens. This bounds repeated contention; it is not a hard real-time limit on arbitrary filesystem or SQL execution. Initialization briefly obtains a writer reservation even when the schema is already current. No lock is held across a provider operation.

Python versions exposing `sqlite_errorcode` use the base result code, including extended busy variants. Python 3.10 falls back only to the exact `database is locked` diagnostic. Other errors, including `SQLITE_LOCKED`, read-only storage and I/O errors, propagate immediately. Persistent contention still fails closed through the existing allowance error path. This change does not declare unavailable storage safe to use.

This is safe transaction recovery before delivery, **not** retrying a model request, a whole send operation, a test or a workflow. Reservation, acknowledgement and uncertain-outcome semantics remain unchanged. In particular, a completed or uncertain provider operation is never replayed to repair a database error. There is no WAL-mode change, timeout increase for ordinary reservations or broad catch-and-ignore policy.

## Regression evidence

[Initialization tests](../../tests/test_delivery_ledger_initialization.py) inject a busy error at each schema stage and verify rollback, connection closure, reopen and preservation of an existing attempt. They also verify immediate propagation of non-busy failures, a finite retry cutoff for legacy/base/extended busy diagnostics, and acquisition of the writer transaction before migration inspection. Eight of these cases failed against the original implementation; all initialization cases pass with the correction.

The [independent sender test](../../tests/test_custom_message_once.py) now covers current and legacy schemas. Both child processes reach a bounded readiness barrier before either is released to deliver. Each case still requires two successful senders and exactly one custom message plus one default message. The focused initialization, custom-once, allowance and activity suites pass 66 tests. This coverage establishes the intended contention and migration behavior; it does not reconstruct the unlogged Windows interleaving.

Provider API alternatives remain analysis-only, as recorded in the separate [API investigation](2026-12-11_provider-api-usage-and-alternatives.md). The local ledger correction was explicitly authorized after the separate CI failure.
