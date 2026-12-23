---
name: econ-solve
description: Start or resume a natural-language proof or counterexample and preserve partial work.
audience: agent
tools: [read_file, create_file, replace_file, command_run]
---

Resume from the latest checkpoint and its exact linked artifacts. Write the strongest current result, assumptions, argument, validity limits, and unresolved steps into `argument`. Preserve discriminating failed approaches as checkpoints with verdict `open`, `partial`, `proof`, `disproof`, or `failed`.

For a counterexample, include a feasibility table and enough exact inputs for an independent calculation. Check both sides of each comparison under the same model before escalating a claim. Keep runs bounded by the user's actual provider and spend authorization.

In Synth Code, run `synth-econ` with `command_run`, keep the project folder inside the workspace and name that folder in `writes`. Each write takes the current `--revision`, which `synth-econ resume PROJECT` gives.

```
synth-econ put PROJECT argument FILE --revision N --actor NAME
synth-econ checkpoint PROJECT --revision N --actor NAME --verdict partial --note NOTE
```
