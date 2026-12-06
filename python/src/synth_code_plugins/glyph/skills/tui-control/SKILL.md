---
name: tui-control
description: Use the authorized UI controls to keep progress visible.
---

# Control the TUI

Keep the screen quiet by default. Use the granted `ui` tool to pin a
status pill when a job runs past 30 seconds, or mount a panel when the user
asks to watch an ongoing run. Read progress from the source. Clear stale
pills after their work settles.

Use the checklist for actual plan items. Use notices for changes the user
needs to see, and follow or expand the user's selected work. Inspect each
typed UI receipt. If the runtime requires confirmation, let the user
accept from the terminal. Respect `agent_ui` settings and user ownership
of the theme, key bindings, notification settings and clipboard.
