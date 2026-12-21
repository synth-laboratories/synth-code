---
name: econ-lean-formalization
title: Lean Formalization & Isolated Replay
stage: 4
view: proof_review
requires_credentials: false
trust_boundary: compiled_only
description: Formalize the pinned theorem statement in Lean and run an isolated replay strictly against the approved target SHA-256, recording status strictly as compiled_only.
---

# 4. Lean Formalization & Isolated Replay

## Purpose
Translate the pinned theorem statement and derivation into a reproducible Lean
module and replay it in an isolated environment against the exact approved
target SHA-256 digest.

## Workflow
1. **Verify Target Digest First:** refuse to formalize or replay if the target
   file's current SHA-256 disagrees with the pinned `TargetApprovalBinding`.
2. **Check Axiom Hygiene:** forbid `sorry`, `admit`, and unreviewed custom
   axioms; record exact `#print axioms` output in compilation diagnostics.
3. **Isolated Replay:** run type-checking in a clean, isolated environment with
   zero network access and capture deterministic build diagnostics.
4. **Record `compiled_only` Status:** emit `mcp:econ/lean.compiled` and update
   `VerificationLedger.compilation = CompilationStatus.COMPILED_ONLY`.

## Non-Negotiable Trust Separation
- **`compiled_only` NEVER implies `semantically_verified` or `human_approved`.**
- A Lean proof can type-check while formalizing the wrong economic model,
  carrying a vacuous hypothesis, or mis-specifying boundary dynamics.
- Both `Proof & Review` and `panels.lua` MUST display an explicit
  `COMPILED ONLY` banner until independent semantic audit completes.
