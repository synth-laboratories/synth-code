---
name: econ-statement
description: Author a precise Lean challenge and independently review the original-to-formal statement correspondence.
audience: agent
tools: [read_file, create_file, replace_file, command_run]
---

Create a trusted `model` file and a `target` challenge containing a declaration named `resolution`. Fix proof direction, quantifiers, units, assumptions, endpoint conventions and nonvacuity before running the candidate proof. Explain what an existential witness must satisfy if the formal domain is a restricted representation.

A reviewer independent of the source, argument, model, and target authors records the statement verdict via `synth-econ review`. Bind to the exact revision. If the model or challenge changes, repeat the review against the new files.

A checked theorem can still be empty. In a Synth Code notebook the check of a theorem with hypotheses gives the statement of its witness, `assumptions.statement` in the receipt. Prove exactly that statement as its own theorem and link it to the claim with the role Witness of the theorem. The kernel compares the two, so a weaker statement is refused.

In Synth Code, run `synth-econ` with `command_run`, keep the project folder inside the workspace and name that folder in `writes`. Each write takes the current `--revision`, which `synth-econ resume PROJECT` gives.

```
synth-econ put PROJECT model FILE --revision N --actor NAME
synth-econ put PROJECT target FILE --revision N --actor NAME
```

The author never records this verdict under another name. If you wrote any of the four artifacts, say that the statement waits for a reviewer.
