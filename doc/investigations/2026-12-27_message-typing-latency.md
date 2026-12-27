# Message typing latency

Custom and default message edits previously saved and rebuilt the target panel for each GTK buffer change. The rebuild recreated the selected editor and every visible queued-message row, and repeated selection synchronization and tray reload requests. A profile of synthetic GTK input with twelve targets and twelve queued items showed three editor rebuild paths per character.

The dashboard now saves message edits atomically as they occur. It updates message previews directly and coalesces the full panel refresh and tray reload until typing pauses. Selection changes, Send now, and window closure flush the pending refresh. The selected target is updated by identity before the refresh, so a delayed callback does not write into a newly selected target. The same path handles the global default message.

In the isolated GTK runner, a 58-character input sample measured each buffer insertion and pending GTK dispatch, excluding fixture setup and explicit flush. Median latency changed from 106.42 ms to 3.55 ms (x29.97) with two targets and no queued items, and from 264.14 ms to 5.60 ms (x47.18) with twelve targets and twelve queued items. These are synthetic local measurements, not guarantees for other systems. The test did not measure the deferred refresh after typing stops.
