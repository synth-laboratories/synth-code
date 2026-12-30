---
name: synth-containers
description: Manage Synth Containers RL rollouts and read their execution and reward journal (not a Docker or Codex sandbox).
audience: operator
offer: synth-containers RL rollouts/rewards (not a Docker or Codex sandbox)
---

`synth-containers` manages Synth Containers RL rollouts and rewards. It is **not**
a Docker sandbox or a way to launch Codex, Mirror, or Grok Build. For isolated
containerized outside-agent runs, use `box_agent_status` and `box_agent_launch`
instead of enabling this pack.

Use the rollout panel for completed attempts, judgments and measured rewards.
An unjudged attempt has no measured reward.
Use `containers_manage` to start a rollout after approval, then keep the returned
rollout ID for attach, logs and stop. Continue logs with the returned cursor.
Use `checkpoints` with the owned rollout ID to list the latest restore-eligible
checkpoint IDs in service order. An empty list means no checkpoint is currently
available to fork. Pass a returned `checkpoint_id` to `fork`. Fork still needs
an approved effect and a runtime that advertises true environment restore.

The owning host registers and connects to the runtime. Use that registration
for start, attach, logs, stop and fork. The retained Glyph feed accepts a local
journal and continues to show its last recorded attempt and reward state.

For the reference Counter fixture, serve
`create_reference_app(ReferenceManagedRuntime.counter_default(), storage_root=...)`
from the pinned Containers package on a loopback port. Use task ID
`counter.default:default`. The `synth-containers serve` command serves catalog
targets and uses a different app factory.

Mount `containers-overview` to follow running, queued, ended and judged rollouts alongside the metrics emitted by the Containers journal.
