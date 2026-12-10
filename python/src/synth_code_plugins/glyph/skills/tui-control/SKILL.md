---
name: tui-control
description: Use the ui tool to keep progress visible in an attached terminal.
audience: agent
tools: [ui]
---

# Control the TUI

The `ui` tool is offered only while an owner terminal is attached. Keep the
screen quiet by default. Observe with `ui` before changing anything. Pin a
status pill when a job runs past 30 seconds, or mount a panel when the user
asks to watch an ongoing run. Clear stale pills after their work settles.

Use the checklist for actual plan items. Use notices for changes the user
needs to see, and follow or expand the user's selected work. Inspect each
typed UI receipt. If the runtime requires confirmation, the user accepts it
in the terminal. Respect `agent_ui` settings and user ownership of the theme,
key bindings, notification settings and clipboard.
