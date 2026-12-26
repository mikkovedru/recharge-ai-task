# Upcoming operation timing

The timeline separates an execution time from an eligibility threshold or estimate. Ready work has no confirmed dispatch time. Paused work and queued follow-ups show unknown execution times. Backoff and grace deadlines are “Not before” thresholds because other conditions can still block dispatch. Quota recovery dates are forecasts rather than promises that work will run at that instant.

Quota pings distinguish saved automatic quota forecasts from fixed schedules. Overdue pings await the scheduler. Running operations and provider-held work show progress states instead of a countdown. Opening the timeline only projects stored state; it does not probe providers or execute work.

A tooltip can retain a reference estimate while explicitly stating that it is not a confirmed execution time. These labels are implemented in `recharge_ai_task/timeline_ui.py` and covered by `tests/test_timeline_ui.py`.

## Prerequisites and queue order

Each row identifies the target and its intended action on separate lines, so a long target name does not hide the action. The tree separates quota pings from messages and goals in two sections. Independent operations appear directly under their section, and a dependent operation nests under one visible prerequisite in the same section. Conditions and tooltips retain every prerequisite, including dependencies outside the provider filter and missing records. The tree avoids cycles and does not invent a link between a quota ping and chat recovery.

Follow-up completion conditions produce explicit completion edges. Unfinished earlier queue entries produce separate submission-order edges. A provider-held native queue entry does not block another native submission, so it does not become an artificial FIFO prerequisite. Failed and unconfirmed entries remain visible because they can block later queued work. Completed entries are omitted and satisfy their completion conditions. Other conditions, such as native task completion, remain named in Conditions without a fictitious operation node.

The tree is a read-only projection of saved conditions and queue order. It does not evaluate external commands or change dispatcher eligibility. Dependent rows show unknown execution times. Expanding or collapsing a section or operation does not execute work, and user collapse choices survive refresh and provider filtering.
