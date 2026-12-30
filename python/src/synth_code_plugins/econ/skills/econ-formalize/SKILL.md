---
name: econ-formalize
description: Formalize an approved economics claim and obtain a Lean replay receipt.
audience: agent
tools: [read_file, create_file, replace_file, command_run]
---

Record the candidate as `solution` and preserve compile diagnostics and axiom output alongside the compiler identity. The `compile` receipt describes those exact bytes. Keep the trusted challenge and candidate separate.

Use `synth-econ replay` with the Lean release the environment pins. `not_replayed` is not a verdict: fix its cause and run again. Preserve verification failures and evidence; do not substitute unsafe imports or broaden permitted axioms to pass a candidate.

In Synth Code, run `synth-econ` with `command_run`, keep the project folder inside the workspace and name that folder in `writes`. Each write takes the current `--revision`, which `synth-econ resume PROJECT` gives.

```
synth-econ put PROJECT solution FILE --revision N --actor NAME
```

When the Lean file is on a notebook page shared with this run, `notebook_lean_try` tries up to 32 steps at one `sorry` in one call, and `notebook_lean_close` tries the usual closing tactics. Put several different steps, up to eight, in one call: each call asks the owner. `no_goal_left_unchecked` is not a verdict. Put the step in the file, compile it and replay it.

Replay runs Lean in a sandbox of its own, which cannot start inside the sandbox of `command_run`. Compile there with Lean itself to find errors. Then give the owner this command with its values filled in, and read the verdict from `synth-econ resume PROJECT` afterwards. A proof that only compiled is not replayed.

```
synth-econ replay PROJECT --revision N
```
