# Provider subagent status sources

## Antigravity

Antigravity stores child conversations in `conversation_summaries.parent_conversation_id`. Session discovery filters child rows before creating Recharge targets. Before this change, the remaining parent status came only from the parent row's `status`; an idle parent therefore appeared idle even when a child row said `CASCADE_RUN_STATUS_RUNNING`. Goal status comes from the parent's persisted conversation steps. A parent without `/goal` can correctly show `No goal` while child work continues.

Recharge now treats a parent as Running when a non-killed, non-archived descendant in the same profile explicitly reports `CASCADE_RUN_STATUS_RUNNING`. This includes nested descendants. Cyclic and malformed ancestry is ignored. The aggregation changes only an idle parent status; it does not replace a native Goal status or override another parent lifecycle value. This relies on Antigravity's summary status being current. No staleness timeout is applied because no reliable lifecycle freshness signal was established.

A read-only inspection of the configured local CLI and Desktop summary databases found no running descendant ancestors at the time of inspection, so it did not reproduce the reported live wait. The source projection returned no Running targets in those profiles. This is a point-in-time observation, not evidence that the original report was absent or that provider behavior is unaffected.

A later read-only inspection of the reported Desktop chat, `Improving Presentation And Navigation Performance` in `overhype`, found the parent and all 18 descendants idle. Three descendants were not killed; the others were killed. Both discovery and `validate_session` returned Idle and No goal. The latest persisted step was a 429 `RESOURCE_EXHAUSTED` error for the chat's model; the previous error was also a quota error. No native Goal was found by the existing Goal parser. These observations confirm the state at inspection, not the state at the earlier automatic skip.

On 2026-12-27, a single authorized Desktop continuation returned an uncertain outcome because Desktop did not confirm acceptance. The latest persisted step remained the same quota error immediately after the attempt. This does not establish whether the text remained in the composer or reached another input. Keep the one-shot attempt marker and do not resubmit until the outcome is reconciled.

The normal automatic watch path originally captured targets once when the watcher started and evaluated that captured status at the execution gate. A formerly Running target could therefore remain blocked after becoming idle. This explains a possible mismatch between the automatic skip and current status, but the historical snapshot cannot establish whether it caused this particular skip. The summary database does not establish whether an explicitly running child can remain stale after a parent terminal error. A child summary modification timestamp does not prove that the child stopped, so Recharge keeps an explicitly running descendant busy even when its timestamp precedes the parent error. For an idle parent without a running descendant, the last persisted step identifies quota exhaustion or another turn error; a later step or native Running state supersedes that terminal error. This leaves stale Running child summaries unresolved until reliable lifecycle evidence is available.

## Other provider adapters inspected

| Provider | Status source inspected | Finding and limit |
| --- | --- | --- |
| OpenCode | `session_v2`/`session` rows in `session_catalog.py` | Confirmed source-level analogue: child rows with `parent_id` are filtered; parent Running requires its own `time_idle IS NULL` and a user message. Recharge now projects explicit started, non-idle, non-archived descendants onto an otherwise Saved parent, including nested descendants. Failed or already Running parent statuses keep precedence. The legacy JSON fallback has parent IDs but no reliable child activity marker, so it remains unchanged. |
| Codex | Owner-scoped live thread snapshot in `codex_ipc.py` and `desktop_tools.py` | The snapshot reads the native parent thread status. The inspected status schema does not expose a child status field. This does not establish whether the desktop keeps a parent active while its subagents run; no live reproduction was available. |
| Claude | Process/session metadata in `session_catalog.py` | A matching Claude process changes the target's open/saved label; it does not set task status to Running. No parent-child task aggregation was found. Runtime behavior during a waiting-child turn was not verified. |
| Muse | Provider session index and transcript metadata | Child/side sessions are filtered from discovery; the adapter does not set task status to Running or aggregate child status. Runtime behavior during a waiting-child turn was not verified. |
| Gemini CLI | Recent transcript file modification time and last record | Status is inferred from recent file writes. No parent-child relation is consumed by this adapter. Runtime behavior during a waiting-child turn was not verified. |

These findings describe the inspected status sources. They do not prove that providers without an explicit child aggregation have the same user-visible bug or are unaffected in live use.

OpenCode regression coverage is in `tests/test_opencode.py`: it checks a live nested descendant, an active child after a failed parent, a never-started child, archived children, finished children, and a single-parent lookup. Tests use synthetic SQLite state; no live OpenCode profile was used to verify this lifecycle projection.
