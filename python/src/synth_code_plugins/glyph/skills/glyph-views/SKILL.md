---
name: glyph-views
description: Mount a width-aware Glyph view from data.
---

# Author a Glyph view

Place `synth-code-view.toml` in the attached run directory or beside the
attached producer file. Use the fold counters `planned`, `ended`,
`judged`, `queued` and `running`. Other fields must match the exact metric
names published by `glyph-status` or by `glyph_manage` in `data.metrics`.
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

For a feed registered as `craftax`, mount the view with
`/layout mount craftax-board craftax glyph-job right.bottom`. Use
`glyph-job-pill` for a compact summary. The same view ID works in a Rex
pane. Verify the 48-, 80- and 96-column frames against captured data.
Check that missing metrics show `?` and measured zero stays visible.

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
trial failures from the producer's failure measurement. Check the visible
values against the source at a running cursor and after completion.

Native completed rollouts can be available before any Glyph attempt receipts.
Keep the native total separate from the attempt and judgment counters.
