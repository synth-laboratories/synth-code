---
name: econ-intake
description: Check the source model and novelty of an economic-theory question before attempting it.
audience: agent
tools: [read_file, create_file, replace_file, command_run]
---

Capture the paper version, page or theorem, quantifiers, model primitives, and exactly what remains open in the `source` artifact. Record ambiguity explicitly. Search the authors’ publications and corrections, later papers, alternate terms and partial results. Record search date, scope, URLs, and the nearest result in `novelty`.

If a prior answer exists, attribute it and distinguish the value of a new construction, sharper statement, or formalization. Preserve the original source question when refining the working claim. Do not include private question text in external searches unless authorized.

In Synth Code, run `synth-econ` with `command_run`, keep the project folder inside the workspace and name that folder in `writes`. Each write takes the current `--revision`, which `synth-econ resume PROJECT` gives.

```
synth-econ bring PROJECT --id ID --question QUESTION --actor NAME
synth-econ put PROJECT source FILE --revision N --actor NAME
synth-econ put PROJECT novelty FILE --revision N --actor NAME
```
