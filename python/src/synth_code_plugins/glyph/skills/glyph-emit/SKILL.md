---
name: glyph-emit
description: Emit Glyph records from research jobs.
audience: operator
---

# Emit Glyph records

A launched research job receives `GLYPH_RUN_DIR`, `GLYPH_RUN_ID` and
`GLYPH_FILE`. A script using `synth_glyph.Writer(GLYPH_RUN_DIR, GLYPH_RUN_ID)`
gets a separately locked producer incarnation. The emitter uses Python's
standard library and can write without the fold binary.

Use stable subject IDs for each request and attempt. Declare the request
before starting the attempt. Finish it with the actual termination reason
and publish its judgment with a measured value or an unavailable reason.
Use a namespaced observational event for each Craftax ReAct step.
Keep the raw job artifacts for audit and use `glyph watch --no-follow` to
verify the fold.

For Craftax GEPA, declare `workload: "gepa"` and `target: "craftax"` on the
run. Emit an authoritative `hillclimb:progress` snapshot with the Glyph
run ID as subject and the originating Hillclimb cursor as `cursor`. Use
the optimizer's published lifecycle, comparable seed and best scores,
score curve, lineage, spend, subscription window, held-out result and
failure count. Put a running development aggregate in `observed_dev` and its
cursor samples in `observed_dev_curve`. Populate `best_score` only from a
completed score tied to the registered validation panel. Use `null` for unavailable measurements. A recorded zero
or an empty set of decisions is valid evidence. A Craftax map requires
actual `craftax:map` rows from the played episode.
