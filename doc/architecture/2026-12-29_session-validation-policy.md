# Session validation and selected policy

`continue_session` validates the session again before routing a message. The validated session supplies current identity and metadata, including status and project directory. Recharge retains the selected recovery policy and tracking key across that refresh. This preserves the selected message and Goal actions, custom messages, and limits without replacing current status with stale selection data.

The earlier validation path returned the discovered session directly and discarded selection policy and tracking information. That behavior predates the Antigravity navigation work. Isolated Antigravity and OpenCode regression cases verify that fresh metadata and the selected policy both reach the provider route.
