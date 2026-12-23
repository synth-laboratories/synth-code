---
name: tui-control
description: Use the ui tool to keep progress visible in an attached terminal.
audience: agent
tools: [ui]
---

# Control the TUI

The `ui` tool is offered only while an owner terminal is attached. Keep the
screen quiet by default. Observe with `ui` before changing anything. Pin a
status pill when a job runs past 30 seconds. Use `ui.panel` to display a
registered source view in the attached terminal. That action does not create
a monitored mount. Clear stale pills after their work settles.

For a view that needs persistent monitoring, send the exact registered source
ID, declared view ID, and freshness requirement with `queue_to` to Visualizer,
when enabled. Wait for a successful `panel_update` receipt naming the panel and
its monitors before reporting the view ready. A queued message or a terminal
display receipt does not establish that monitoring was created.

Use the checklist for actual plan items. Use notices for changes the user
needs to see, and follow or expand the user's selected work. Inspect each
typed UI receipt. If the runtime requires confirmation, the user accepts it
in the terminal. Respect `agent_ui` settings and user ownership of the theme,
key bindings, notification settings and clipboard.

When Core has the swift_panel action, use it directly for a general Mac panel.
Call ui with `{"request":{"action":"observe"}}` and use the returned state
revision. For example, at revision 0 use
`{"request":{"action":"swift_panel","expected_revision":0,"id":"builds","panel":{"title":"Builds","subtitle":"This week","style":"bars","unit":"%","rows":[{"label":"Passed","value":87}]}}}`.
Replace data with the same id and latest revision. Send a null panel to
remove it. Up to four panels can each have 1–24 rows. Metrics and tables
also accept text. A pending change needs confirmation. A committed change
is saved and does not establish that the Mac host is showing it.
