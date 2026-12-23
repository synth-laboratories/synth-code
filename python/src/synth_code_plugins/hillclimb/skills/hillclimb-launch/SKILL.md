---
name: hillclimb-launch
description: Launch a Hillclimb campaign from a workspace request, wake on its end with monitors, and report hillclimb_results.
audience: agent
tools: [enable_pack, create_file, replace_file, read_file, glyph_mount, hillclimb_launch, monitor_list, monitor_create, hillclimb_results]
---

# Launch a Hillclimb campaign

Each step is one tool call. The owner approves `enable_pack`, `glyph_mount` and
`hillclimb_launch`. Report only numbers a tool returned.

1. **Enable the packs.** Call `enable_pack` with `{"pack": "glyph"}`, then with
   `{"pack": "hillclimb"}`. An enabled pack returns `already_enabled: true`.
2. **Write the request.** Use `create_file` to write a top-level workspace `.toml`,
   for example `campaign.toml`. Use `replace_file` with the `read_file` revision
   to edit one. The file must be a `synth.run.request.v2` request:
   `schema_version = "synth.run.request.v2"`, `[limits]` and `[affordances.target]`.
   For a GEPA launch, set `[execution_override] algorithm = "gepa"`.
   For staging Craftax, put `shoal = "staging"` inside
   `[affordances.target.tasks.native_craftax]`, never at the top level.
3. **Write the view.** Use `create_file` to write `synth-code-view.toml`. Read the
   `glyph-views` guide for its fields.
4. **Read both back.** Call `read_file` on the request and on
   `synth-code-view.toml`. Their `sha256` values are `request_sha256` and
   `view_spec_sha256`. `read_file` reads at most 24 KiB, so keep the request
   under that size.
5. **Mount Glyph.** Call `glyph_mount` with `{"request_sha256": ..., "view_spec_sha256": ...}`.
   Keep the receipt's `source` (`craftax-<16 hex>-<run>`).
6. **Launch.** Call `hillclimb_launch` with these values:
   - `algorithm`: `"gepa"`. Use `ar-single` or `ar-swarm` only when the user picks
     experimental autoresearch.
   - `request`: `"craftax-<first 16 hex of request_sha256>.toml"`. This is a private
     launch name, not your workspace file name.
   - `request_sha256`: all 64 hex characters.
   - `cost_usd_max`: a string such as `"3.00"`. The approved cap overrides the
     request's own limit.
7. **Set monitors.** Call `monitor_list`. Unless it already shows `finished` and
   `failed` monitors for the mount's `source`, call `monitor_create` once for each:

   ```json
   {"id": "campaign-finished",
    "spec": {"source": {"type": "hillclimb", "run": "<mount source>"},
             "condition": {"type": "finished"},
             "every": {"type": "on_commit"}, "debounce_ms": 0, "cooldown_ms": 0,
             "on_fire": {"badge": {"type": "none"}},
             "expires": {"type": "after_fire"}, "retention": "run_scoped"}}
   ```

   Use `"id": "campaign-failed"` and `"condition": {"type": "failed"}` for the second one.
8. **Read results.** Call `hillclimb_results` after launch, when a user asks during
   the run, and when a monitor wakes you. Report the following:
   - the lifecycle;
   - the held-out mean delta, with its paired 95% CI and `n`;
   - the selected policy against the seed;
   - rollouts and spend.

   A null `held_out` means nothing was measured yet. Never report it as 0.

## Refusals and reruns

- A launch refusal names its code and stage. Fix the cause, then call again.
  Don't change the request after `glyph_mount`, because a new digest needs a
  new mount.
- In one session, each `request_sha256` launches once. A second launch of the
  same digest is refused while the first is pending, running or done.
- To run again, change the request (for example its limits) so it has a new digest.
  Then read it back, mount and launch again. If the user says "rerun" after a
  frozen-policy confirmation, first ask whether they want that confirmation again
  or a fresh optimization, before you propose paid work.
