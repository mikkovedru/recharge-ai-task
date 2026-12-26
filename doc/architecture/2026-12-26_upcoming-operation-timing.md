# Upcoming operation timing

The timeline separates an execution time from an eligibility threshold or estimate. Ready work has no confirmed dispatch time. Paused work and queued follow-ups show unknown execution times. Backoff and grace deadlines are “Not before” thresholds because other conditions can still block dispatch. Quota recovery dates are forecasts rather than promises that work will run at that instant.

Quota pings distinguish saved automatic quota forecasts from fixed schedules. Overdue pings await the scheduler. Running operations and provider-held work show progress states instead of a countdown. Opening the timeline only projects stored state; it does not probe providers or execute work.

A tooltip can retain a reference estimate while explicitly stating that it is not a confirmed execution time. These labels are implemented in `recharge_ai_task/timeline_ui.py` and covered by `tests/test_timeline_ui.py`.
