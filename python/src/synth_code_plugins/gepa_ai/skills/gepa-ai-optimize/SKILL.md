---
name: gepa-ai-optimize
description: Optimize a text component with upstream gepa as an approved background script, traced by OptimizationTrace; wake on finished, failed or a new best.
audience: agent
tools: [create_file, replace_file, read_file, credential_list, script_launch, monitor_list, monitor_create, script_result]
---

# Optimize with upstream gepa

`gepa` is a package your script imports. You have no shell: write the script and
the data files, then run them with `script_launch`.

## 1. Design the optimization

- **Seed candidate:** a dict that maps each component to its starting text, for
  example `{"system_prompt": "..."}`. The component you optimize is the trace's `lever`.
- **Adapter:** an object with three members.
  - `evaluate(batch, candidate, capture_traces=False)` returns
    `gepa.core.adapter.EvaluationBatch(outputs, scores, trajectories)`, with one
    score per item. `trajectories` is `None` unless `capture_traces` is set.
  - `make_reflective_dataset(candidate, eval_batch, components_to_update)` returns
    `{component: [{"Inputs": ..., "Generated Outputs": ..., "Feedback": ...}]}`.
  - `propose_new_texts = None`.
- **Splits:** train, validation and held-out sets with no shared items. Pass the
  validation item IDs, in valset order, as `valset_ids`. The held-out set is
  scored only after the optimization ends.
- **Reflection LM:** a callable that takes a prompt string and returns the
  completion. `packages` cannot install extras, so call the provider yourself.
- **Budget:** `max_metric_calls` caps evaluator calls. State it, and the cost of
  the model calls behind it, to the user before you launch.

## 2. Write the files

Write the data, for example `data/rows.json` with `{id: {"text": ..., "label": ...}}`
and the split lists, and the script with `create_file`. Then `read_file` each
one for its `sha256`. The script runs from a snapshot of these files, so it
opens them by their workspace paths. It may write only the trace's Glyph
directory and `$SYNTH_CODE_OUTPUT_DIR`.

```python
import json, os, urllib.request
from gepa import optimize
from gepa.core.adapter import EvaluationBatch
from synth_code.gepa_ai_trace import OptimizationTrace

data = json.load(open("data/rows.json"))
rows, train, val, test = data["rows"], data["train"], data["val"], data["test"]
LEVER = "system_prompt"
seed = {LEVER: "Return the one intent label that fits the message."}

def chat(system, user):
    request = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps({"model": "gpt-4o-mini", "messages": [  # the model the user chose
            {"role": "system", "content": system}, {"role": "user", "content": user}]}).encode(),
        headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
                 "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(request, timeout=120))["choices"][0]["message"]["content"]

class Adapter:
    propose_new_texts = None

    def evaluate(self, batch, candidate, capture_traces=False):
        outputs, scores, traces = [], [], []
        for key in batch:
            row = rows[key]
            prediction = chat(candidate[LEVER], row["text"]).strip()
            outputs.append(prediction)
            scores.append(1.0 if prediction == row["label"] else 0.0)
            traces.append({"text": row["text"], "label": row["label"], "prediction": prediction})
        return EvaluationBatch(outputs=outputs, scores=scores,
                               trajectories=traces if capture_traces else None)

    def make_reflective_dataset(self, candidate, eval_batch, components_to_update):
        records = [{"Inputs": t["text"], "Generated Outputs": t["prediction"],
                    "Feedback": "correct" if t["prediction"] == t["label"] else f"expected {t['label']}"}
                   for t in eval_batch.trajectories]
        return {component: records for component in components_to_update}

adapter = Adapter()
trace = OptimizationTrace(target="intents", lever=LEVER, valset_ids=val)
with trace:
    result = optimize(seed_candidate=seed, trainset=train, valset=val, adapter=adapter,
                      reflection_lm=lambda prompt: chat("You improve instructions.", prompt),
                      max_metric_calls=150, callbacks=[trace.callback],
                      display_progress_bar=False)
    best = result.candidates[result.best_idx]
    trace.held_out(result.best_idx,
                   {key: adapter.evaluate([key], seed).scores[0] for key in test},
                   {key: adapter.evaluate([key], best).scores[0] for key in test})
json.dump(best, open(os.path.join(os.environ["SYNTH_CODE_OUTPUT_DIR"], "best_candidate.json"), "w"))
```

Pass `trace.callback` to `optimize`, not `trace` itself. Call `trace.held_out`
inside the `with` block, after `optimize`, with the same keys in both dicts.

## 3. Launch

1. Call `credential_list` with `{}`. It lists names only, from the daemon
   environment and the workspace root's `.env` and `.env.*` files; add
   `{"dotenv_paths": ["<absolute path>"]}` for a `.env` elsewhere the user
   names. Never `read_file` a credential or `.env` file.
2. Call `script_launch` with these arguments:

   ```json
   {"name": "intents-gepa", "script": "optimize.py", "script_sha256": "<sha256>",
    "inputs": [{"path": "data/rows.json", "sha256": "<sha256>"}],
    "timeout_seconds": 1800, "network": true,
    "credentials": [{"name": "OPENAI_API_KEY", "source": {"type": "env"}}],
    "packages": ["gepa==0.1.4"]}
   ```

   `timeout_seconds` is at most 1800. The owner approves the launch. Keep the
   receipt's `stream`.

## 4. Monitor

Call `monitor_list`. For each of the four conditions below that it doesn't
already show on this stream, call `monitor_create`:

```json
{"id": "intents-gepa-finished",
 "spec": {"source": {"type": "glyph", "stream": "<receipt stream>"},
          "condition": {"type": "finished"},
          "every": {"type": "on_commit"}, "debounce_ms": 0, "cooldown_ms": 0,
          "on_fire": {"badge": {"type": "none"}},
          "expires": {"type": "after_fire"}, "retention": "run_scoped"}}
```

Change only `id` and `condition` for the other three:

- `{"type": "failed"}`
- `{"type": "new_best", "field": "valset_best", "better": "higher"}`
- `{"type": "threshold", "field": "heldout_mean_delta", "op": "lt", "value": 0}`

## 5. Report

When a monitor wakes you, call `script_result` with `{"stream": "<receipt stream>"}`.
It returns the lifecycle and reason, the final measurements, stdout and stderr
tails, and the text of the files in `$SYNTH_CODE_OUTPUT_DIR`. Large files are
cut off. Report the following:

- the best validation score (`valset_best`) against the seed;
- the held-out mean delta (`heldout_mean_delta`);
- the metric calls used;
- how many candidates were accepted, how many proposals were rejected, and how
  many evaluations were invalid.

If the user wants the best candidate in the workspace, write the text of
`best_candidate.json` from the output files with `create_file`.

- **Held-out delta below 0:** the selected candidate is worse than the seed on
  unseen data. Say so, and don't recommend adopting it.
- **failed:** the run raised. Read the reason and the stderr tail. A
  `ReceiptFailures` reason means upstream dropped callback errors. Fix the
  adapter or the data, then relaunch.
- **in_doubt:** the script timed out or was killed. Lower `max_metric_calls` or
  the validation size, then launch again.
