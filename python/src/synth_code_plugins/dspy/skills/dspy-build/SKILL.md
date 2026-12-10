---
name: dspy-build
description: Build a DSPy program, compile it as an approved background script with CompilationTrace, and wake on finished, failed or a new best score.
audience: agent
tools: [create_file, replace_file, read_file, credential_list, script_launch, monitor_list, monitor_create, monitor_delete, script_result]
---

# Build and compile a DSPy program

DSPy is a package your script imports. You have no shell: write the script and
the data files, then run them with `script_launch`.

## 1. Design the program

- **Signature:** typed inputs and outputs, for example `"text -> label"`, or a
  `dspy.Signature` class with a docstring that states the task.
- **Module:** start with `dspy.Predict` or `dspy.ChainOfThought`. Write a
  `dspy.Module` only when the task has several steps.
- **Metric:** `metric(example, prediction, trace=None)` returns a bool or a float
  between 0 and 1. Keep it cheap and deterministic.
- **Splits:** a train set and a separate validation set of `dspy.Example`s, each
  marked with `.with_inputs(...)`. Never score on the train rows.
- **Optimizer and budget:** choose an optimizer that evaluates on the validation
  set, because only evaluations produce scores and wake monitors. Plain
  `BootstrapFewShot` does not evaluate.
  - `BootstrapFewShotWithRandomSearch` suits small sets. Its cost is set by
    `num_candidate_programs` and `max_bootstrapped_demos`.
  - `MIPROv2` suits about 50 or more examples. Set `auto` to `"light"`,
    `"medium"` or `"heavy"`.

  Total model calls grow with the number of candidates times the validation size.
  State the budget to the user before you launch.

## 2. Write the files

Write the data, for example `data/train.jsonl` and `data/val.jsonl`, and the
script with `create_file`. Then `read_file` each one for its `sha256`. The
script runs from a snapshot of these files, so it opens them by their workspace
paths. It may write only the trace's Glyph directory and `$SYNTH_CODE_OUTPUT_DIR`.

```python
import json, os
import dspy
from dspy.teleprompt import BootstrapFewShotWithRandomSearch
from synth_code.dspy_callback import CompilationTrace

def load(path):
    return [dspy.Example(**json.loads(line)).with_inputs("text") for line in open(path)]

train, val = load("data/train.jsonl"), load("data/val.jsonl")
dspy.configure(lm=dspy.LM("openai/gpt-4o-mini"))  # the model the user chose; reads OPENAI_API_KEY

def metric(example, prediction, trace=None):
    return example.label == prediction.label

optimizer = BootstrapFewShotWithRandomSearch(
    metric=metric, num_candidate_programs=4, max_bootstrapped_demos=2, num_threads=4)
trace = CompilationTrace(program="intent-classifier")
with trace, dspy.context(callbacks=[trace]):
    best = optimizer.compile(dspy.ChainOfThought("text -> label"), trainset=train, valset=val)
best.save(os.path.join(os.environ["SYNTH_CODE_OUTPUT_DIR"], "program.json"))
```

`CompilationTrace` must wrap the whole compile and be in DSPy's callbacks.
Otherwise no scores are recorded and only the script's exit wakes you.

## 3. Launch

1. Call `credential_list` with `{}`. It lists names only, from the daemon
   environment and the workspace root's `.env` and `.env.*` files; add
   `{"dotenv_paths": ["<absolute path>"]}` for a `.env` elsewhere the user
   names. Never `read_file` a credential or `.env` file.
2. Call `script_launch` with these arguments:

   ```json
   {"name": "intent-classifier", "script": "compile.py", "script_sha256": "<sha256>",
    "inputs": [{"path": "data/train.jsonl", "sha256": "<sha256>"},
               {"path": "data/val.jsonl", "sha256": "<sha256>"}],
    "timeout_seconds": 1800, "network": true,
    "credentials": [{"name": "OPENAI_API_KEY", "source": {"type": "env"}}],
    "packages": ["dspy==3.5.0"]}
   ```

   `timeout_seconds` is at most 1800. The owner approves the launch. Keep the
   receipt's `stream`. Name each credential by the source `credential_list`
   showed it in; a launch naming a source that does not hold the name is refused
   with `script_credential_missing`.
3. **Relaunching after a fix:** send the same `packages` and the same credential
   sources as the last launch, changing only `script_sha256` (and `inputs` if
   you changed them). Without `packages`, the script runs without DSPy.

## 4. Monitor

Call `monitor_list`. For each of the four conditions below that it doesn't
already show on this stream, call `monitor_create`:

```json
{"id": "intent-classifier-finished",
 "spec": {"source": {"type": "glyph", "stream": "<receipt stream>"},
          "condition": {"type": "finished"},
          "every": {"type": "on_commit"}, "debounce_ms": 0, "cooldown_ms": 0,
          "on_fire": {"badge": {"type": "none"}},
          "expires": {"type": "after_fire"}, "retention": "run_scoped"}}
```

Change only `id` and `condition` for the other three:

- `{"type": "failed"}`
- `{"type": "new_best", "field": "best_validation_pct", "better": "higher"}`
- `{"type": "threshold", "field": "evaluations_failed", "op": "gt", "value": 0}`

For a long-running compile, add a separate stall monitor on the same Glyph
stream. Use `{"type": "stale", "after_ms": 120000}` with
`"every": {"type": "interval", "ms": 5000}` and `"expires": {"type": "after_fire"}`.
Choose a stall threshold shorter than the approved compile timeout and longer
than a normal evaluation. When it wakes, check `script_result` before reporting a
stall. If compilation has settled, report its actual lifecycle and delete any
remaining stall monitor with `monitor_delete`.

## 5. Report

When a monitor wakes you, call `script_result` with `{"stream": "<receipt stream>"}`.
It returns the lifecycle and reason, the final measurements, stdout and stderr
tails, and the text of the files in `$SYNTH_CODE_OUTPUT_DIR`. Large files are
cut off. Report the following:

- the best validation score (`best_validation_pct`, in percent);
- how many evaluations ended and how many failed;
- the saved program, from `program.json` in the output files.

The output directory is not the workspace. When the request asks to save, keep or
export the program "in the workspace", "here" or to a named file, write that text
with `create_file` before you report: reporting where the run kept it does not do it.

- **failed:** the run raised. Read the reason and the stderr tail. DSPy reports a
  metric's error as a generic `Exception`, so check the metric, the data fields
  and the credentials before you fix and relaunch. To fix the script, `read_file`
  it and send `replace_file` the **whole** new file: `content` replaces every
  line, so sending only the changed lines would delete the rest.
- **in_doubt:** the script timed out or was killed. Lower the budget or the
  validation size, then launch again.
- **`evaluations_failed` above 0 while running:** at least one evaluation raised.
  Decide with the user whether to let it finish.
