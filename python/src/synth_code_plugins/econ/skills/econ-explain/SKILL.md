---
name: econ-explain
description: Write a one-page explanation and traceable manuscript for a verified or provisional economics result.
audience: agent
tools: [read_file, create_file, replace_file, command_run]
---

Write `explanation` and `manuscript` as distinct artifacts. Start with the answer and mechanism, present one fully worked witness, and link claims and assumptions to the exact supporting model, equation or proof declaration. Call out scope limits from the reviews. Use short paragraphs and explain units.

When the reader identifies a missing step, revise the affected file, preserve the earlier draft, and describe the changed passage. Recheck didactic review and version-specific comprehension after revision. Keep benchmark scoring separate from editorial work.

In Synth Code, run `synth-econ` with `command_run`, keep the project folder inside the workspace and name that folder in `writes`. Each write takes the current `--revision`, which `synth-econ resume PROJECT` gives.

```
synth-econ put PROJECT explanation FILE --revision N --actor NAME
synth-econ put PROJECT manuscript FILE --revision N --actor NAME
```
