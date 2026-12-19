# Goal navigation after removal of Chat actions

## Failure and confirmed cause

The 2026-12-19 automatic continuation of `Expand webcam support across Linux` stopped before native Goal activation. The log reported that the sidebar Chat actions button was unavailable while the task was `systemError` and its Goal was `usage_limited`. Those states permit recovery; they did not cause this navigation failure.

App-scoped accessibility inspection of the verified desktop router peer found two sidebar representations of the reported chat. Both exposed Pin chat and Archive chat instead of Chat actions. Hovering the rows did not reveal the old button. Their `context-menu-focus` marker identifies the replacement row layout. A right click inside the row opened an unnamed native menu with a Copy submenu. That submenu retained its Copy name and Copy deeplink action. The prior [renderer and sidebar investigation](2026-11-29_native-goal-renderer-and-sidebar.md) describes the older button layout and the still-applicable Copy submenu fallback.

This confirms the installed layout is incompatible with a required Chat actions button. The historical log alone cannot reconstruct every transient UI condition during the failed attempt.

## Compatibility path and guards

[Native Goal navigation](../../recharge_ai_task/desktop_goal_ui.py) still prefers an exposed Chat actions button and supports revealing that older button by hover. When the observed replacement layout has Pin chat or Unpin chat plus Archive chat, it can open that exact row's context menu. It never activates Pin or Archive.

Before right clicking, the helper rechecks the row layout, rejects an already-open menu, rechecks row visibility and bounds, checks that the click point lies inside the verified foreground window, and checks foreground ownership again. It requires a unique newly visible menu with the expected Copy submenu or direct Copy deeplink action. Existing canonical clipboard-ID verification follows. A title match, the layout marker, a right click or a menu-opening acknowledgement cannot authorize Resume goal. The selected sidebar row, exact canonical ID, unchanged backend Goal identity and unique native Resume goal button remain required.

Successful Copy deeplink closes the context menu. Failure does not send Escape or activate another menu command to dismiss it: Escape outside a menu can stop a running turn. An unresolved context menu can require dismissal before retrying. Recharge continues to preserve the clipboard through its existing helper lifecycle.

## Verification and limits

The focused regression reproduced the reported Chat actions timeout before the fix. Coverage includes direct and grouped Copy deeplink menus, pinned and unpinned rows, preexisting or ambiguous menus, a changing row layout, an ordinary Copy action, a click point outside the verified window and focus loss immediately before clicking. Existing tests retain the older button/submenu behavior and Goal activation guards. See [the regression tests](../../tests/test_desktop_goal_ui.py).

A live navigation-only verification reached canonical chat ID `01a1a687-2d5a-78c0-ac64-60cf07a1444f` and verified it twice through the corrected code. The original selected chat, clipboard, pointer and foreground window were restored. The saved Goal status was `active` before and after, and the native control was Pause goal. No Resume, Pause or Send action was invoked. Actual quota-stopped Goal activation with this replacement menu remains unverified because the reported Goal was already active during verification.
