# Shared provider quota summary columns

The top quota All tab uses a single GTK grid for providers with quota data. The provider or pool caption, 5-hour window and weekly window occupy shared columns. Shared allocation aligns the weekly values across Codex, Claude, Muse and Antigravity even when labels or reset details wrap. Provider order remains unchanged.

Antigravity has a provider heading and separate Gemini and Claude/GPT bullet rows. Disabled buckets remain visible. Missing standard windows are labeled unavailable; differently timed and additional windows retain their original labels below the provider row. A daily or other limit is never relabeled as a 5-hour limit. Extra-credit availability and stale-observation warnings remain visible.

Providers without shared quota observations retain their existing explanations. The UI does not invent a quota window for a provider that cannot expose one. A refresh footer remains last in the summary.

The grid creates stable selectable labels and updates their markup in place. This preserves a deliberate text selection during countdown ticks. Switching provider tabs clears accidental focus selection across all summary cells. Horizontal scrolling stays disabled; cells wrap in the existing compact vertical viewport.

See the [earlier dashboard information architecture](2026-11-14_dashboard-information-and-controls.md) for provider detail pages and general information retention. The summary implementation is in [provider_monitor_ui.py](../../recharge_ai_task/provider_monitor_ui.py), with pure window formatting in [target_ui_helpers.py](../../recharge_ai_task/target_ui_helpers.py). [Layout tests](../../tests/test_provider_layout_ui.py) cover shared weekly positions, spacing and wrapped text at normal and narrow widths in light and dark themes. [Formatting tests](../../tests/test_ui_decomposition.py) cover shuffled, disabled, missing and additional windows.
