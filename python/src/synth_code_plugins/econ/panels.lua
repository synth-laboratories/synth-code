-- Portable cross-host surface orchestration for the optional first-party Econ pack.
-- Runs inside Synth Code's sandboxed Lua 5.x runtime (`python/synth_code/surface_lua.py`).
-- Enforces strict trust separation: Lua orchestration may display `compiled_only`,
-- `provisional_understanding`, `unverified`, or `stale`, and can NEVER promote a
-- surface to `semantically_verified` or `human_approved`.

synth.surface.register({
  id = "econ.research",
  title = "Research · Econ",
  kind = "glyph",
  view = "research",
  trust_state = "unverified",
  credentials_required = false,
})

synth.surface.register({
  id = "econ.proof_review",
  title = "Proof & Review · Econ",
  kind = "glyph",
  view = "proof_review",
  trust_state = "compiled_only",
  credentials_required = false,
})

synth.surface.register({
  id = "econ.learn_publish",
  title = "Learn & Publish · Econ",
  kind = "glyph",
  view = "learn_publish",
  trust_state = "provisional_understanding",
  credentials_required = false,
})

synth.scene("econ.research", {
  visible = { "econ.research" },
  hidden = { "econ.proof_review", "econ.learn_publish" },
  layout = "beside_pill",
})

synth.scene("econ.proof_review", {
  visible = { "econ.proof_review" },
  hidden = { "econ.research", "econ.learn_publish" },
  layout = "beside_pill",
})

synth.scene("econ.learn_publish", {
  visible = { "econ.learn_publish" },
  hidden = { "econ.research", "econ.proof_review" },
  layout = "beside_pill",
})

synth.scene("econ.tutor", {
  visible = { "econ.proof_tutor" },
  hidden = { "econ.research", "econ.proof_review", "econ.learn_publish" },
  layout = "beside_pill",
})

-- SEP-3415 Lean compilation event: always displays an explicit `compiled_only` badge
-- and NEVER implies semantic verification or publication approval.
synth.on("mcp:econ/lean.compiled", {
  id = "econ_on_lean_compiled",
  cooldown_ms = 250,
  coalesce_key = "target",
  coalesce_window_ms = 250,
}, function(ev, ctx)
  local target = ev.payload.target or "statement.lean"
  local sha = ev.payload.sha256 or ""
  synth.log("info", "econ lean compiled (compiled_only) target=" .. tostring(target))
  synth.surface.update("econ.proof_review", {
    trust_state = "compiled_only",
    badge = "COMPILED ONLY",
    target = target,
    target_sha256 = sha,
    stale = false,
  })
  synth.surface.show("econ.proof_review", {
    placement = "beside_pill",
    focus = false,
  })
end)

-- Exact-file SHA-256 invalidation: any edit to a pinned statement/manuscript target
-- marks downstream Proof & Review and Learn & Publish surfaces stale immediately.
synth.on("econ.target_changed", {
  id = "econ_on_target_changed",
}, function(ev, ctx)
  local target = ev.payload.target or ev.payload.path or "statement.lean"
  local new_sha = ev.payload.sha256 or ev.payload.new_sha256 or ""
  synth.log("warn", "econ target changed; invalidating downstream checks for " .. tostring(target))
  synth.surface.update("econ.proof_review", {
    stale = true,
    trust_state = "stale",
    badge = "STALE",
    target = target,
    target_sha256 = new_sha,
    reason = "target_modified",
    invalidated_checks = {
      "lean_replay",
      "independent_audit",
      "didactic_review",
      "human_publication_approval",
    },
  })
  synth.surface.update("econ.learn_publish", {
    stale = true,
    trust_state = "stale",
    badge = "STALE",
    target = target,
    target_sha256 = new_sha,
    reason = "target_modified",
    invalidated_checks = {
      "didactic_review",
      "human_publication_approval",
    },
  })
  synth.surface.snapshot("econ.proof_review", {
    reason = "target_changed_invalidation",
  })
end)

-- Didactic teach-back update: strictly `provisional_understanding`.
synth.on("econ.didactic.updated", {
  id = "econ_on_didactic_updated",
}, function(ev, ctx)
  synth.surface.update("econ.learn_publish", {
    trust_state = "provisional_understanding",
    stale = false,
    stage = ev.payload.stage or 1,
  })
  synth.surface.show("econ.learn_publish", {
    placement = "beside_pill",
    focus = false,
  })
end)

-- Out-of-process panel crash isolation.
synth.on("panel.crashed", {
  id = "econ_on_panel_crashed",
}, function(ev, ctx)
  local pid = ev.payload.panel_id or "econ.proof_review"
  synth.surface.hide(pid)
  synth.surface.update(pid, {
    crashed = true,
    status = "Crashed - Restart",
  })
end)

-- Portable cross-host scene keybinds.
synth.keybind("alt+1", "scene:econ.research", { description = "Open Econ Research view" })
synth.keybind("alt+2", "scene:econ.proof_review", { description = "Open Econ Proof & Review view" })
synth.keybind("alt+3", "scene:econ.learn_publish", { description = "Open Econ Learn & Publish view" })
synth.keybind("alt+4", "scene:econ.tutor", { description = "Open Econ Proof Tutor view" })
synth.keybind("alt+0", "surface.hide_all", { description = "Hide all Econ surfaces" })
