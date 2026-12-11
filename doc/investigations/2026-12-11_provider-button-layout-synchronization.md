# Provider-button layout synchronization

## Problem and environment

[Issue 2](https://github.com/mikkovedru/recharge-ai-task/issues/2) records an intermittent assertion that the provider group wraps below the recipient heading after expanding counts. The original failure occurred in the v1.2 Ubuntu 24.04 GTK 3/Xvfb/Openbox Release job. Its log did not record allocations, so the exact historical frame sequence cannot be reconstructed. This investigation uses the same native layout stack and Python 3.12 locally.

## Confirmed mechanism

The original test pumped GTK events for 220ms and assumed window geometry was final. GTK layout and the window manager's configure response are asynchronous. A preferred-size change can be visible to a size request before its allocation and the native window size have caught up. [Gtk.Window.resize](https://docs.gtk.org/gtk3/method.Window.resize.html) is a request, not a synchronous allocation barrier.

A reduced native header probe with the same compact provider group observed an initial window width of 460px and group natural width of 265px. Expanding to six providers with counts of 1000 raised the group's natural width to 703px and the window's minimum width to 709px. After processing the configure/layout cycle, the window grew to 709px and the group wrapped. Thus the old test comment about wrapping “without resizing” missed a window-manager resize caused by the new minimum width.

A 300ms high-priority GLib idle callback reproduced stale allocation in 9 of 10 reduced-probe transitions: natural width 703px but allocation still 265px, with the group still beside the heading. The callback consumed the fixed pump's deadline before all native resize/frame work arrived. This is an observed synchronization defect, not proof of the exact load that caused the historical CI failure. Freezing GDK repaint updates alone did not reproduce it.

## Correction and regression boundary

### A competing dashboard writer

The first synchronization-only candidate passed the complete local GTK suite and the [Release checks](https://github.com/mikkovedru/recharge-ai-task/actions/runs/48841619977), but its independent [CI desktop job](https://github.com/mikkovedru/recharge-ai-task/actions/runs/48841620081/job/150182834707) failed on attempt 1. No job was rerun. The new timeout diagnostics showed a 742px window, a 286px allocated/natural provider group and the heading/group still on one row. The group was no longer requesting the expanded-count width. Waiting longer could not repair this input change.

The test had removed the actual header from a still-live dashboard. Its two-second runtime poll can call `_summary`, which calls `RecipientPanel.render` and sets provider counts from the four selected fixture targets. Reparenting a widget does not detach its former owner's references or callbacks. A controlled runtime refresh with invalidated render state deterministically replaced `All (6000)` with `All (4)`. This establishes a second race in the fixture, independent of GTK's delayed allocation. The historical v1.2 log still cannot distinguish which race it encountered.

After the dashboard interaction checks, the corrected fixture removes the header and destroys the dashboard before adding the header to the probe. Destruction removes its timers and makes pending `_background` completions ignore the closed window. The probe retains the real native header but has one count writer. The test verifies that runtime polling is stopped and that the expanded count remains `All (6000)`. Timeout diagnostics also include all captions so a future input overwrite is distinguishable from stale layout.

### Bounded native allocation

The [native sizing test](../../tests/test_provider_button_sizing_ui.py) now waits, with a three-second deadline, for the current preferred group width to be allocated and for the expected wrapped or centered geometry. It applies the barrier to narrow-window, wide-window, expanded-count and restored-count transitions. Timeout diagnostics include the stage, window size, allocated heading/group rectangles and preferred group width.

All original caption-size, centered-text, same-row, in-bounds, keyboard-selection and wrap assertions remain. There are no workflow retries, exception swallowing, relaxed thresholds or production-layout changes. A permanently incorrect layout still fails the bounded wait. Normal and deliberately delayed-frame cases run as separate test parameters. Before the synchronization change, the delayed case failed the same wrap assertion while the normal case passed; after the change, both passed.

The regression models delayed main-loop/frame progress directly and isolates the header from background dashboard writers. It does not claim that every possible window manager, theme or scheduling condition is covered. Future geometry tests should control both their inputs and the state they measure rather than extending a fixed sleep. Related asynchronous initial-pane restoration findings remain in the [pre-1.2 review](2026-12-11_provider-review-before-1.2.md#native-interface-tests).
