# Selected execution-history copying

The execution-history table supports multiple selection. Copy details returns only the selected rows' stored detail messages, separated by a blank line, in displayed order. Copy all data returns a JSON array containing every stored field for those rows. This includes the full retained message, not the 160-character display preview.

Both actions are available from the row context menu and toolbar buttons. Ctrl+Shift+C copies details; Ctrl+C copies all data when the history table has focus. Right-clicking an already selected row preserves the multi-selection. Right-clicking an unselected row scopes the menu to that row. Empty selection disables the actions and leaves the clipboard unchanged.

Selection is tracked by activity event ID and restored across a history refresh when those events remain visible. Clipboard export uses the history's already-sanitized stored records and does not bypass activity privacy, secret redaction or retention limits. No provider request or delivery action runs when selecting, viewing or copying history.

The implementation is in [history_ui.py](../../recharge_ai_task/history_ui.py). [History tests](../../tests/test_history_ui.py) cover exact detail-only output, complete multiline records, full retained messages, real pointer context menus, toolbar copying, keyboard shortcuts, refresh selection and empty selection.

The history search matches session titles, details and full retained messages, using case-insensitive substring matching. It searches the stored message before the table preview is truncated, and combines with the provider, project, action and status filters.

The global view loads the newest 3,000 retained events before applying its filters. Storage retention remains independently configurable; its default is 10,000 events and 30 days. Older retained events beyond the view limit are not shown in this view.
