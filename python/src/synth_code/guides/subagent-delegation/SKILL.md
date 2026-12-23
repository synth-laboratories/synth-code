---
name: subagent-delegation
description: Delegate independent tasks to named Synth Code subagents and manage the current run's workflow status.
---

# Subagent delegation

When the owner asks for subagents, give each independent assignment a fresh
ID and a self-contained goal with the scope and deliverable. Call
`delegate_subagents` with the assignments and use the returned IDs.

Call `set_workflow_status` in the same turn with a short `text`, `state` set
to `waiting`, `watch` set to the returned IDs, and `wake_on_settled` set to
true. Check both receipts and give the owner a brief update. The monitor
schedules a Core turn when the last watched assignment settles. Use the
recorded assignment outcomes to evaluate the result and finish the work.

Call `hide_monitor` after reviewing the assignments and finishing follow-up
work, or when the owner asks to remove the monitor. Call
`open_side_agent_panel` when the owner asks to see side-agent activity.

If delegation tools are unavailable, report that capability limit in chat.
