---
name: glyph-views
description: Write synth-code-view.toml and mount a width-aware Glyph view with glyph_mount for staged Hillclimb launches.
audience: agent
tools: [enable_pack, create_file, replace_file, read_file, glyph_mount]
---

# Author a Glyph view

Use `glyph_mount` **only** when launching a staged Hillclimb `.toml` request; it
requires both `glyph` and `hillclimb` packs to be enabled and ready. For local
offline evals or already-registered Glyph sources, use `workspace_evaluate`,
`glyph_summarize`, or `queue_to(role="visualizer", ...)` instead.

Call `enable_pack` for `glyph` and `hillclimb` if either is not enabled. Write
`synth-code-view.toml` in the workspace with `create_file` (or `replace_file`
with the revision `read_file` returned), read it back with `read_file` for its
exact SHA-256, and call `glyph_mount` with that `view_spec_sha256` and the staged
request's `request_sha256`. The owner approves the mount; the approved view digest
covers this file and the panel waits for the approved launch.

To mount the installed layout for an experimental Hillclimb run, use a one-line
`synth-code-view.toml` containing `profile = "ar-single"` or `profile = "ar-swarm"`.
Use the request’s selected algorithm.

Use the fold counters `planned`, `ended`, `judged`, `queued` and `running`.
Other fields must match the exact metric names the Glyph fold publishes
(the `glyph-status` view lists them).
Examples include `means reward` and `termination completed` when the
fold reports them. The pack also publishes `recorded steps` for Harbor
step records, `recorded rollouts` for Containers rollout records,
`recorded episodes` for Craftax episode records and `pareto records` for
Hillclimb Pareto records when those records are present. Raw producer
fields such as `n_output_tokens` or `cost_usd` are selectable only if
the source publishes them as named metrics.

```toml
name = "Craftax"
icon = "◇"
role = "brand"
pill = ["ended", "planned"]

[tiers]
48 = ["ended", "planned"]
80 = ["ended", "planned", "judged"]
96 = ["ended", "planned", "judged", "means reward"]
```

The mounted panel renders the `glyph-job` view; `glyph-job-pill` is its
compact summary and the same view ID works in a Rex pane. Each tier lists the
fields shown at that pane width (48, 80 and 96 columns). A missing metric shows
`?` and a measured zero stays visible.

Set `overview = true` above `[tiers]` to keep attempt progress and status counts
visible across widths. With the overview, tiers select additional fields such
as mean reward and reported outcomes. Without it, tiers control the whole
metric list.
Use `[widgets]` to request a width-specific map or separate progress lanes,
for example `96 = ["lanes", "craftax-map"]`.
For a Craftax map, the producer supplies a `craftax:map` extension containing `rows` as
equal-length strings, up to 24 rows and 96 characters per row. A stream
that only records a grid digest shows `Craftax map ?`. When a recorded
map cannot fit the available pane, enlarge the pane to see the whole
grid. A settled Craftax view labels the map as the last observation.

## Craftax GEPA

A Glyph run with `workload = "gepa"` and `target = "craftax"` gets the
Craftax GEPA view automatically. Its first row shows the current development score during evaluation, or
the selected policy’s development score when the native result identifies it. A sidecar can choose the same focus and
widgets without changing the view implementation.

```toml
name = "Craftax GEPA"
icon = "◇"
role = "brand"
overview = true
focus = "best-vs-seed"
pill = ["ended", "planned"]

[tiers]
48 = ["rollouts completed", "failures", "spend", "held-out", "subscription window"]
80 = ["rollouts completed", "failures", "spend", "held-out", "subscription window"]
96 = ["rollouts completed", "failures", "spend", "held-out", "subscription window"]

[widgets]
48 = ["score-curve", "lineage", "craftax-map"]
80 = ["score-curve", "lineage", "craftax-map"]
96 = ["score-curve", "lineage", "craftax-map"]
```

`Current dev` is a running aggregate and may fall as rollouts finish. Its
curve records observations at native cursors. Reserve `Best` for a completed
validation score bound to the registered panel. `Seed` requires a completed
seed measurement on that panel. Show `?` while either measurement is unknown. `Held-out Δ` uses the
paired held-out result and displays the interval only when the producer
reports both bounds. A rejected candidate is a lineage decision. Count
trial failures from the producer's failure measurement.

Native completed rollouts can be available before any Glyph attempt receipts.
Keep the native total separate from the attempt and judgment counters.

## Multi-episode evaluations (`eval`)

A Glyph run with `workload = "eval"` (or `eval:episode_step` / `eval:episode_result`
records) automatically selects the multi-episode evaluation scoreboard and trajectory
evidence view. Declare all seed requests first, start attempts when workers launch,
emit bounded `eval:episode_step` and `craftax:map` observations at committed steps,
and finish each attempt with an authoritative `eval:episode_result` and `judgment`
(`measured` for eligible results including genuine zero, or typed `unavailable`).
Provisional checkpoint rewards stay distinct from settled measured judgments.
Select any seed row in `glyph-job` and press Enter to open `glyph-evidence` for its
achievement chronology, exact map frame, checkpoint digest, and stop reason.

## Per-step rollout schema (`EpisodeStep`)

To support action-level comparisons and linked stepping across two arms, emit `eval:episode_step`
records carrying `step`, `action`, `achievements` (array; empty when none unlocked yet), and optional
`position: [x, y]`. The backend folds bounded per-step trajectory and achievement-delta records
(up to 512 steps per lane, 32 unlocks per step) using the `EpisodeStep` contract:

- `run`, `arm`, `seed`: run, policy/arm, and seed identifiers.
- `step`: non-negative integer step index.
- `action`: recorded action string or `null` when absent.
- `unlocked`: newly unlocked achievement names at `step` (delta, not repeated totals).
- `position`: optional `[x, y]` coordinate pair, or `null` when unrecorded.
- `available` / `unavailable_reason`: explicit unavailability metadata. Unrecorded steps stay
  `Unavailable` and are never coerced to `0`.

`craftax:episode_step` capture streams are also parsed when present in a Glyph recording; because
capture streams omit achievement deltas and positions, those records retain `position: null` and
`unavailable_reason: "achievements_unavailable"`.

## Studio views and mark kinds (`AuthoredView`)

`RecipeHost` validates `AuthoredView = Recipe | StudioView`. Use `synth.glyph-recipe.v1` for
tabular/paired single-source summaries, or use `synth.glyph-studio-view.v1` (`view_id`, `title`,
`kind`, bounded `params`) to mount `synth_glyph.studio` 0.0.3 views:

| `kind` | When to mount | Key bounded `params` |
| --- | --- | --- |
| `filmstrip` | Live or settled 5x2 wall across seeded worlds | `columns` (1–12), `filter_expr` (`all`, `missing:<m>`, `has:<m>`, `tag:<t>`, `id:<p>`), `step`, `seed` |
| `achievement_diff` | Compare gained and lost achievements across two runs or arms (reports `No divergence` on a healthy twin) | `baseline_source`, `candidate_source`, `baseline_arm`, `candidate_arm`, `seeds` (1–64), `seed`, `mark_kind` |
| `heatmap` | Inspect achievement attainment matrix across seeds (`null` renders `Unavailable`) | `achievements` (1–64), `seeds` (1–64), `seed`, `baseline_arm`, `candidate_arm` |
| `aligned_rollouts` | Line up baseline and candidate steps for one selected seed (adds ghost-path overlay when positions exist) | `seed` (required), `baseline_source`, `candidate_source`, `baseline_arm`, `candidate_arm`, `step` (0–100000), `window` (1–64), `link_group` |
| `step_scrubber` | Drive a shared cursor across linked panes with jump-to-first-divergence while keeping `run`, `seed`, and `revision` bound | `seed` (required), `baseline_arm`, `candidate_arm`, `step`, `window`, `link_group` |
| `storyboard` | Package a bounded read-only step tour (1–64 beats) | `storyboard_id`, `beats` (required: `step`, `trial`, `milestone`, `ghost`, `saliency`, `viewport_mode`, `filter_expr`, `label`, `hold_ms`) |

Unknown `kind` values, unbounded parameters, unknown parameter keys, and viewer-local keys
(`draft`, `draft_text`, `selection_key`, `scroll_offset`, `placement`, `pane_id`, `split_ratio`,
`window_bounds`, `focus_pane`, `local_layout`) are refused fail-closed. When `synth_glyph.studio`
0.0.3 is absent, Studio adapters return an explicit `studio_unavailable` sentinel without drawing
placeholder zeros.

### Supported `mark_kind` values

Both `Recipe.mark_kind` and `StudioView.params.mark_kind` validate strictly against:

- Studio marks (`synth_glyph.studio.marks`): `spark_line`, `thin_bar_list`, `upset_matrix`,
  `percentile`, `kde_curve`, `occluded_ridge`, `density_beeswarm`, `survival_km`, `radial_chord`,
  `alluvial_flow`, `quantile_whiskers`, `isolines`.
- Domain marks: `craftax.terrain_map`, `dspy.compile_span`.

### Saving and applying a view to the next candidate

Call `save_authored_view` (or `RecipeHost.save_view`) to export the active `Recipe` or `StudioView`
atomically with `origin_run`, `origin_seed`, and `origin_revision` provenance and zero local UI
state. Call `apply_authored_view_to_candidate` (or `RecipeHost.apply_saved_view`) to verify digests,
rebind `candidate_arm` / `candidate_source` onto a new candidate recording via `transfer_to_recording`,
and apply the view while keeping the composer draft, selection, and scroll position unchanged.

### Built-in read-tier Rex Studio pane (`gridworld`, `optimizer`)

To open a bundled read-only `synth_glyph.domain_packs` view inside an isolated Rex split pane, run
`synth-code rex-view studio --pack <gridworld|optimizer> --source <path> [--socket unix:<endpoint> --apply]`.
Only `gridworld` (`gridworld.glyph.toml`) and `optimizer` (`optimizer.glyph.toml`) are admitted; folded
`kernel/records.sqlite` stores open read-only with a `0o600` UDS control socket (`<= 103` bytes).
Agent interaction stays on the read-tier `GlyphHostMCPProxy` (`panel_list`, `panel_get_state`,
`panel_step`, `panel_set_params`, `panel_annotate`, `panel_snapshot`); write-tier actions remain
blocked with `write_tier_requires_view_intent`. Keep `author_glyph_view` scoped to
`synth.glyph-recipe.v1` rather than arbitrary `synth.glyph-studio.v1` SQL authoring.
