---
name: econ-review
description: Independently audit model correspondence and mathematical validity for a Synth Econ result.
audience: agent
tools: [read_file, create_file, replace_file, command_run]
---

Use two distinct reviewers, independent of the relevant artifact authors. Economic audit compares queue or behavioral primitives, signs, units, equilibrium, quantifiers, support and completion conventions to the cited source. Test an exact boundary case and identify whether correctness of the formal claim suffices for the economic claim.

Before either verdict, try to break the statement, in this order. File what you find as an objection.

1. Hypotheses that can never all hold. Look for a contradiction between them, then give values that satisfy every one.
2. A small counterexample. Try 0, 1, equal values, one agent, one period and the boundary of each inequality.
3. A Lean statement that is not the text. Weaker: an extra hypothesis, a special case, a constant that the text leaves free. Stronger: a hypothesis of the text is missing, or more is claimed.
4. Lean's default values outside a function's usual domain. `x / 0 = 0`, `2 - 3 = 0` on `Nat`, `Real.sqrt (-1) = 0`, and a sum over an empty index set is 0. Name the hypothesis that keeps each one out.

The note of a verdict says what each of the four tries found. A proof that compiles answers none of them.

Mathematical audit independently scrutinizes the natural argument, axioms and exact target replay. Tie each key claim to a declaration or checkable calculation. Record an accepted or rejected verdict for each audit. File unresolved objections against the specific artifact; close them after revisiting the revision.

In Synth Code, run `synth-econ` with `command_run`, keep the project folder inside the workspace and name that folder in `writes`. Each write takes the current `--revision`, which `synth-econ resume PROJECT` gives.

```
synth-econ review PROJECT economic accepted --revision N --actor NAME --role agent --note NOTE
synth-econ object PROJECT argument --revision N --actor NAME --note NOTE
```

If you wrote an artifact that the audit covers, you are not its reviewer. File objections, record no verdict, and say which audit still waits for a reviewer.
