---
name: synth-hillclimb-status
description: Follow optimizer outcomes and target-specific evidence.
---

Use the Glyph run panel for progress, measured spend, frontier, lineage, and paired comparisons. The legacy Canvas remains available for retained sources. An idle Glyph board does not settle a run by itself.

Use the operator panel to inspect recorded projects, reports, meters, and provider availability. Meter units remain separate. Receipt totals and estimates retain their source labels. Live AR projects, report acknowledgements, and budget forecasts depend on Hillclimb v0.3.0 and its operator records.

The locked local backend supports the reviewed Hillclimb 0.2.2 GEPA candidate. Launch and resume require native paid-spend approval. Pause, cancel, and reply require a committed mutation approval. A launch requires a `synth.run.request.v2` TOML file in private backend state (or top-level in the workspace matching `request_sha256`), its SHA-256, and an explicit USD cap. Set `execution_override.algorithm = "gepa"` for the GEPA candidate and let the optimizer select the topology; for staging Craftax runs, set `shoal = "staging"` inside `[affordances.target.tasks.native_craftax]` (never as a top-level key). The approved USD cap overrides the request file value. Later operator releases must be re-locked and qualified before availability changes.

Use the Canvas to inspect measured cost and score. Use the Craftax viewport
for local state and the HealthBench scatter for independent policy comparisons.

## Follow a Glyph journal

Attach the run projection and, if needed, the operator projection under distinct source IDs.

```sh
synth-code source-feed hillclimb RUN_SOURCE --source-spec hillclimb-glyph --endpoint /absolute/glyph/run
synth-code source-feed hillclimb OPERATOR_SOURCE --source-spec hillclimb-operator --endpoint /absolute/glyph/run
```

Keep the original source specification when reattaching an existing source ID.

The Craftax observer `python -m synth_code.hillclimb_glyph RUN_DIRECTORY GLYPH_DIRECTORY`
uses the local Hillclimb daemon's visuals endpoint for live GEPA seed and lineage.
Set `--visuals-socket` if the socket is outside the standard local run or
`HILLCLIMB_HOME/sockets` locations. The observer leaves live evidence unknown
when the same-run snapshot is unavailable or does not match the results epoch.
At completion, the retained Hillclimb result supplies seed and lineage after
its native run ID, status and epoch match the current results. A follow waits
within its configured timeout for a stale or missing export to be replaced.
Current dev reports Hillclimb's current running mean and can move down as
evaluations settle. Best completed validation score requires evidence for
the registered validation keys. A completed result with a frozen policy
reports the selected policy's dev score separately.


## Open exported run results

The headless results action reads settled local runs from a bounded private
copy of the run directory. Keep the complete retained directory and its CAS.
For transfers, use a consistent export produced at the source. Live runs use
the follow action.

Attach a local results file with `synth-code source-feed hillclimb SOURCE
--results-file /absolute/path/results.json`. Use `hillclimb results RUN_ID
--directory RUN_DIR --json` with Hillclimb versions that support that command.

For a run created by Hillclimb 0.1.0, use its original installed CLI to export
the offline status. Wrap the preserved status fields in the results envelope
before attaching the file. The command needs the original run ID and directory.

```sh
hillclimb status "$run_id" --directory "$run_dir" --offline --json > legacy-status.json
jq '{schema_version: "hillclimb.cli.results.v1", run_id,
     summary: {run_id, status, algorithm_id, rollouts_completed, spent_micros}}' \
  legacy-status.json > results.json
```

The legacy status export carries lifecycle, rollout count and cost. Score
measurements absent from that export remain unknown.

## Request a bounded native launch

Given the prepared private request name, its SHA-256 and the declared USD cap,
use the installed CLI on the same owning Synth Code workspace, state and run.
The command requests native approval.

```sh
synth-code --workspace "$WORKSPACE" --state "$STATE" --run "$RUN" \
  plugins call hillclimb launch \
  --arguments '{"algorithm":"gepa","request":"NAME.toml","request_sha256":"SHA256","cost_usd_max":"CAP"}'
```

Keep the returned effect ID and wait for the owner to review the request in
the approval pane. After the same effect is approved and delivered, the
installed operator command dispatches the same arguments with `--effect EFFECT`.
The native call allows one dispatch for that effect. If dispatch is in doubt,
have the owner recover the original operation and run identity before retrying.

Right after `hillclimb_launch` succeeds, check `monitor_list` for the mounted
`craftax-...` source; unless monitors already exist for it (for example from
Advisor), call `monitor_create` for both `finished` and `failed`
(`source: {"type": "hillclimb", "run": "<source>"}`,
`condition: {"type": "finished"}` / `{"type": "failed"}`,
`every: {"type": "on_commit"}`, `debounce_ms: 0`, `cooldown_ms: 0`,
`on_fire: {"badge": {"type": "none"}}`, `expires: {"type": "after_fire"}`,
`retention: "run_scoped"`) so you wake automatically on settlement instead of
polling.
