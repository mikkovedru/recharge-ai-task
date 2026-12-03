# Verify loaded chat state before delivery

## Problem and confirmed code path

An automatic message could be submitted when the desktop chat's status was unavailable or not loaded. `_send_thread` caught status-read errors, replaced the state with `None`, and then sent a normal message. It also treated the task state as advisory and did not protect a completed native Goal. This is a confirmed unsafe fallback in the code. Without the user's original runtime trace, it is not proven to be the sole cause of their particular incident.

A cached status is insufficient for delivery decisions. A chat that appears unloaded can have completed its work while quota recovery was waiting. Likewise, a Goal can complete during native activation, before the optional message is sent.

## Current behavior

`delivery_status.load_status` reads the exact desktop owner's live snapshot. If the task is not loaded, is unavailable, the Goal field is unavailable, or reading fails, it opens only the selected chat, reacquires its owner and polls for a verified state within a bounded interval. A loading failure or still-unknown state prevents sending. A malformed protocol/schema diagnostic remains in the error even when loading also fails. Native read-only observation and exact-ID loading are separate from signal delivery.

Automatic messages are withheld for completed/protected/paused native Goals and for already-running/waiting tasks. Native Goal recovery also checks the loaded state before deciding and checks completion again after activation. New-chat startup may intentionally activate its newly created paused Goal and deliver its initial message during that new turn. Explicit manual messages may steer or override a known state, but they still cannot send against unreadable/unloaded status. Existing independent message-after-Goal handling remains subject to these live-state checks.

A skipped action does not consume its allowance or one-use message. When verified completion ends startup, the pending task is materialized without sending the remaining initial message or creating another chat. Decision/status entries record the observed message/task status, Goal status, source and send/skip/load decision in the activity log and configured process logs. They do not duplicate prompt contents. Initial snapshots, load attempts, verified completion and withheld messages are distinguishable; “No goal” is only recorded when the snapshot actually exposes the Goal field.

## Evidence and limits

`tests/test_delivery_status.py` covers unloaded-to-complete, unloaded-to-idle, missing task/Goal fields, snapshot failure, loading failure, protected/running state, explicit manual steering, combined actions and completion during Goal activation. These cases assert that no send/steer occurs when status cannot be verified or automatic continuation is excluded, and that skipped signals preserve allowances. Existing protocol tests retain incompatible-schema diagnostics and action-accounting coverage.

These regression checks use isolated protocol fixtures, not a live paid model turn. Completion protection uses statuses exposed by the native desktop snapshot; idle without a native Goal does not itself prove that an arbitrary task is complete. Claude/Muse session and window integrations have different status capabilities and do not gain a Codex-style live snapshot from this change. Their existing native acceptance/identity checks remain unchanged.

Related: [new chat creation and writer handoff](../architecture/2026-12-01_new-chat-creation.md).
