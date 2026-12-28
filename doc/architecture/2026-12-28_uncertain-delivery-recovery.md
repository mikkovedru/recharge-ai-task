# Uncertain delivery recovery

Recharge treats an external message or Goal operation without a provider acknowledgement as `uncertain`. The durable idempotency record blocks automatic replay until one exact operation is reviewed. A quota count reset may clear local allowance counters, but it does not clear the uncertain idempotency record, undo provider-side usage, or resend the operation.

The target UI exposes `Review delivery` only when unresolved records exist. The dialog shows the provider, target, action, timestamp, evidence, and remaining operation count. `Already sent`, `Not sent`, and `Discard` map to the supported `accepted`, `rejected`, and `cancelled` idempotency resolutions. The dialog never resends.

The dialog records an explicit user decision after chat inspection; it does not automatically infer acceptance or non-delivery. A separate read-only Antigravity diagnostic helper validates the exact profile, CID, window/PID, endpoint ownership, unique page, and composer identity without requiring the chat to be idle. Input and submission retain the stricter idle guard. An evidence-based review must also account for concurrent watchers or headless jobs and changes in native history; an empty composer alone does not establish non-delivery.

Resolving an intent does not send anything or reset local allowance counters. A later manual send still uses the target's current delivery policy, allowances and native identity checks. An unacknowledged operation must not be replayed automatically.

Evidence limits: a native draft that exactly matches the requested text is not a delivery acknowledgement. In the 2026-12-28 Antigravity investigation, the exact composer draft remained present after the guarded attempt, the page and composer had focus, and the Send message control remained disabled; the conversation database still had no matching user step. These observations confirm an unacknowledged operation, but do not establish whether the disabled predicate came from quota state, framework editor state, or another provider condition. The recovery path must therefore retain the uncertain record and require review instead of retrying or treating the draft as sent.
