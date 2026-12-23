---
name: glyph-sources
description: Follow a Glyph run, producer file or supported imported source.
audience: operator
---

# Follow a Glyph source

Give the feed a short source ID, such as `craftax`. Pass the source ID
immediately after `glyph`. Pass the file or directory path after
`--endpoint`. Use these commands for a saved Harbor producer file.

```sh
glyph watch --no-follow ./harbor/run.ndjson
synth-code --run RUN source-feed glyph craftax --endpoint ./harbor/run.ndjson
```

Replace `RUN` with the owning Synth Code run ID. Keep that feed running and
enter `/layout mount craftax-board craftax glyph-job right.bottom` in the
owning terminal. Here `craftax-board` names the mount, `craftax` names the
source, and `glyph-job` names the view. A Harbor job directory, a Synth
Containers or Hillclimb Glyph directory, or an ad-hoc `GLYPH_FILE` can be
used as the endpoint with the same argument order.
A `synth-code-view.toml` in the attached run directory or beside the
attached producer file selects the view's fields (see `glyph-views`).

Call the `glyph_manage` tool with `{"op":"status","source":"craftax"}`
to inspect the feed's counters and the exact published names in
`data.metrics`. Mount `glyph-status` for the same fields or
`glyph-trials` for attempt outcomes. Once the view is mounted, use
`rex-view open` with the same source ID and view ID to show it in Rex.

For the owning terminal's committed journal, attach first, then run
`synth-code --run RUN source-feed glyph journal --journal`. The reader projects committed turns, per-step
usage and grades into one producer from the run. The journal remains the
source of record. `export --format glyph --output PATH` creates a separate
snapshot, and `export --format atif` writes committed message text to stdout.


## Follow a native Hillclimb Craftax run

From the same host as the run directory, start a read-only observer in a fresh
output directory:

```sh
python -m synth_code.hillclimb_glyph RUN_DIRECTORY GLYPH_DIRECTORY
```

Attach the directory to an existing Synth Code run with
`synth-code source-feed glyph craftax --endpoint GLYPH_DIRECTORY`. Mount
`glyph-job` for the `craftax` source. The adapter samples the installed
Hillclimb `results --json` command and reads its terminal result export. It exits on a terminal result or the
configured deadline. Use `--once` for a one-time snapshot. To show a reported
Codex subscription window, supply the official launch status log with
`--subscription-log`.


For a live Craftax GEPA run, attach the producer with a fresh source ID
before launching the workload, then mount `glyph-job`. A fresh ID uses
Glyph dialect v2 for structured optimizer progress. Existing v1 sources
retain their original registration and general attempt counters.
The current development curve records the CLI’s running `dev` aggregate.
For live seed and lineage, the adapter can read a single run-bound visuals
response. A headless producer without that endpoint can leave both unknown. Trial-level state and
failures stay unknown when the public results command does not report them.
Held-out confidence intervals and map rows require an upstream export.

## Reopen a local Temper autoresearch run

For an existing Hillclimb AR-single or AR-swarm run, read the producer run ID
and mode from its receipt. Preserve the full ID. Project the archive into a
fresh directory in the owner's workspace using the installed Synth Code Python:

```sh
python -I -m synth_code_plugins.hillclimb.temper_glyph "$archive" "$projection" \
  --follow --expected-run "$producer_run_id" --mode "$mode"
```

Here `archive` is the Hillclimb run directory, `projection` is the Glyph
output directory, and `mode` is `ar-single` or `ar-swarm`. Register the
projection with the Synth Code session that will display it:

```sh
synth-code --workspace "$workspace" --run "$session_run_id" \
  source-feed glyph "temper-$producer_run_id" --source-spec glyph --endpoint "$projection"
```

Keep the feed attached. In the owning session, Core can use the `ui` tool
to observe the available bindings. Select `glyph-job` on that exact source,
request the panel, and let the owner approve it in the composer. On reconnect,
use the same session and source. A request to review an archive requires
only read access to its evidence. Reserve the Hillclimb launch flow for an
explicit request to start a new run.
