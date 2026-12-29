# Antigravity Desktop chat navigation

On Linux, the desktop route can reveal a saved chat before delivery when one Antigravity window has an existing, PID-owned loopback debugging listener and `xdotool` is available. The capability probe is read-only and does not start a debugging server. It checks the process executable and user, window owner, unique window and listener ownership. If this capability is absent, delivery retains the existing active-window or headless ACP route; Open chat only raises the available window.

When the capability is present, navigation verifies the profile, conversation database, process identity and exact conversation ID. It activates the window and selects only a unique visible, unobscured sidebar link for that ID. It then verifies the exact composer on the same owned page. Failure after capability selection stops delivery and does not fall back to ACP. Navigation does not enter or submit text. The delivery path refreshes session status after navigation, retains the selected recovery policy and tracking key, and repeats automatic task and goal guards before the existing verified window send.

The sidebar link must be visible and the foreground window and page must remain stable. An absent, obscured or ambiguous link fails closed. The existing window send also requires its active-chat checks and message acceptance verification. A successful reveal alone does not establish that a message was sent.

A live navigation-only check changed the selected chat from Saved to Open without adding a user message. A later normal manual delivery was accepted and the task became Running. Automatic delivery and job completion were not verified by that check.
