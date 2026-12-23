---
name: synth-subagents
description: Follow delegated work with a task dock and linked inspector.
audience: operator
---

Use the typed node tools to launch or message subagents. Select a node in the
dock to inspect its goal and status. Use stable node and tool IDs for links.

When reporting a decision after a delegated finding arrives, append
`[used:node-id]` for a finding that informed the change or
`[deferred:node-id]` for one deliberately set aside. Substitute the actual
node ID. Leave outstanding or failed assignments unacknowledged.
