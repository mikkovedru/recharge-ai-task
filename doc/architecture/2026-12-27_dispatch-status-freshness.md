# Dispatch status freshness

A target's discovery snapshot can become stale while a watcher waits for quota. A startup Running status must not permanently block later recovery after the chat stops. Selected actions, limits and tracking identity remain policy inputs; activity status needs a current source.

For shared-quota session providers, the watcher calls `validate_session` immediately before the execution gate. It merges the fresh snapshot with the selected policy and tracking key. Unreadable or explicitly unavailable status, changed identity or changed project path withholds the dispatch. The delivery adapter still performs its own final validation.

Codex thread delivery already loads the exact desktop owner and verifies live task and Goal state before an action. Its watcher sets the explicitly scoped `defer_codex_thread_status` gate flag so an old discovery snapshot cannot prevent that validation. The flag only applies to Codex thread targets. It defers task activity, approval and Goal-pause decisions to the strict native transport checks; it does not bypass quota, global/provider pause, profile, identity, uncertainty, budget, power or settings checks. Other callers retain the default gate behavior.

Window targets have no equivalent authoritative chat activity source. Their behavior remains unchanged; a window identifier must not be used to invent a current chat status.

Regression coverage in [watch session freshness](../../tests/test_watch_session_freshness.py), [execution gate](../../tests/test_execution_gate.py) and [Goal control](../../tests/test_goal_control.py) checks stale versus current activity, unavailable data, identity changes and native Codex running/approval protection. See [provider status sources](../investigations/2026-12-27_provider-subagent-status.md) for parent/subagent and terminal-error evidence limits.
