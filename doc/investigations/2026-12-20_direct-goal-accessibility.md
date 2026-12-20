# Direct application accessibility when the shared bus socket is missing

## Confirmed failure and recovery path

The 2026-12-20 Goal attempt failed before chat navigation: the session launcher advertised `/run/user/1000/at-spi/bus_0`, but its filesystem socket was missing. The launcher, original bus daemon and registry remained running. The verified ChatGPT desktop process still owned an independent listening socket under a private `at-spi2-*` directory. A read-only connection to that listener returned matching kernel PID/UID credentials, its original application bus name and the native application root and frame.

AT-SPI supports direct application connections through [GetApplicationBusAddress](https://gnome.pages.gitlab.gnome.org/at-spi2-core/devel-docs/doc-org.a11y.atspi.Application.html). Its [client implementation](https://gnome.pages.gitlab.gnome.org/at-spi2-core/coverage/atspi/atspi-misc.c.html) uses a private connection to the returned address. The installed ATK bridge creates its listener when an ordinary client requests this address. An existing listener therefore permits recovery without reconnecting the application to a new shared bus. This qualifies the earlier [missing-bus investigation](2026-11-07_missing-accessibility-bus.md): a shared socket failure does not always require a service or desktop restart.

## Implementation and identity constraints

[Direct accessibility](../../recharge_ai_task/direct_accessibility.py) is a fallback for unavailable native Goal discovery, including an application absent from the shared registry. Timeouts remain distinct and do not trigger transport switching or request replay. The existing shared-bus path remains preferred.

Discovery reads only the verified desktop PID's socket descriptors and its kernel UNIX listener table. It accepts a unique AT-SPI listener owned by that process, with a same-user socket in a private directory. It does not scan or connect to other applications' endpoints. Before any accessibility query, the actual connection's kernel peer credentials must match the verified PID and current UID. The peer handshake has a cancellable deadline.

The peer connection sends no bus-daemon Hello. It routes calls directly to the peer while retaining the application's original bus name for strict cross-application reference checks. Native object traversal, Collection queries and actions use the same scoped wrappers. No global Cache.GetItems calls, system setting changes, service restarts, chat restarts or direct Goal database writes are introduced. A failed or timed-out native action remains uncertain and is never replayed.

Exact current chat ID, unchanged Goal identity, foreground ownership, clipboard preservation and a unique Resume goal control are still mandatory. The prior [sidebar compatibility fix](2026-12-19_goal-sidebar-context-menu.md) remains necessary after transport recovery.

## Verification and limitations

A private native GTK fixture exposes an existing peer listener, then simulates a missing shared connection. Goal preflight recovers through the real direct protocol, reads its native controls and activates a fixture button. Synthetic regressions cover listener ownership, private directories, missing and ambiguous listeners, mismatched kernel credentials, invalid application references, scoped object references, connection deadlines and failed actions without replay. See [the tests](../../tests/test_direct_accessibility.py).

The real desktop's direct socket was reachable while the shared socket remained missing. Exact-chat navigation verified the reported target twice and exposed Resume goal without acting. The saved target had Goal disabled, so an initial recovery check stopped before navigation. After the user approved one Goal-only test, the normal delivery path succeeded: the quota-stopped Goal became active, its turn was active, its identity and budget were unchanged, and no prompt was sent. The saved checkbox was not re-enabled. A later read of the latest turn confirmed approximately 15 minutes of execution before a new provider usage-limit denial; the persisted Goal returned to usageLimited. The host's general usage snapshot still allowed ordinary usage, so that snapshot alone did not establish this chat's availability. The precise quota scope or account distinction behind that denial was not established. No second recovery action was sent.

This fallback requires an existing direct listener, readable Linux process metadata and matching peer credentials. It cannot create an AT-SPI interface inside an application that never enabled accessibility. If neither transport is available, the original transport diagnostic remains visible with the direct-connection failure detail. The historical process that removed the shared socket is unproven. The previous outer GUI test command omitted the already documented private runtime directory and was unsafe; test isolation is tracked separately.
