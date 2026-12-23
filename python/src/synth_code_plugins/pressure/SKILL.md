---
name: pressure
description: Record and retrieve scoped feedback memory with the synth-code pressure commands.
audience: operator
---

# Pressure

Scoped feedback memory under `memory/pressure/`. Record what you learn while working so the
next session starts with it. The pack is off until `synth-code plugins enable pressure` is approved.

- Record: `synth-code pressure record <kind> "<title>" "<body>" [--scope project|user] [--tag T]`.
  `kind` is `mistake`, `learning`, `desire`, `papercut` or `decision`. `project` (default) applies
  to this repository, `user` everywhere. Title is one line; body carries the evidence.
- Change a decision: record a new `decision` with `--supersedes <old id>`. The old decision stays
  readable and is listed as superseded.
- Retrieve: `synth-code pressure retrieve [--kind K] [--record-state current|superseded]` prints each
  record with the path and commit it was read at.

Current records appear in the `MEMORY.md` index at session start (`pressure/<id> · <kind> · <title>`);
retrieve the body before acting on one. Never put secrets in a record; writes are redacted.
