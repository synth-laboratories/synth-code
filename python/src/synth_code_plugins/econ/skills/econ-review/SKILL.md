---
name: econ-review
description: Independently audit model correspondence and mathematical validity for a Synth Econ result.
audience: agent
tools: [read_file, create_file, replace_file, command_run]
---

Use two distinct reviewers, independent of the relevant artifact authors. Economic audit compares queue or behavioral primitives, signs, units, equilibrium, quantifiers, support and completion conventions to the cited source. Test an exact boundary case and identify whether correctness of the formal claim suffices for the economic claim.

Mathematical audit independently scrutinizes the natural argument, axioms and exact target replay. Tie each key claim to a declaration or checkable calculation. Record an accepted or rejected verdict for each audit. File unresolved objections against the specific artifact; close them after revisiting the revision.

In Synth Code, run `synth-econ` with `command_run`, keep the project folder inside the workspace and name that folder in `writes`. Each write takes the current `--revision`, which `synth-econ resume PROJECT` gives.

```
synth-econ review PROJECT economic accepted --revision N --actor NAME --role agent --note NOTE
synth-econ object PROJECT argument --revision N --actor NAME --note NOTE
```

If you wrote an artifact that the audit covers, you are not its reviewer. File objections, record no verdict, and say which audit still waits for a reviewer.
