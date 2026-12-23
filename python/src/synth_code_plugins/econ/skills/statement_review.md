---
name: econ-statement-review
title: Exact-Target Statement Review & SHA-256 Pinning
stage: 3
view: proof_review
requires_credentials: false
trust_boundary: pinned_target
description: Freeze the exact formal and natural-language theorem statement, check quantifier fidelity against the economic model, and pin its exact-file SHA-256 digest.
---

# 3. Statement Review & Exact-File SHA-256 Pinning

## Purpose
Prevent silent theorem drift by reviewing the exact target file line by line and
binding all downstream verification checks to its exact SHA-256 digest via
`TargetApprovalBinding`.

## Checklist
1. **Quantifier & Domain Fidelity:** confirm every hypothesis in the formal
   statement matches the economic model (e.g., positive demand slope $b > 0$,
   strictly positive capacities $\mu > \lambda > 0$, discount factors
   $\delta_1, \delta_2 \in (0, 1)$).
2. **No Vacuous Hypotheses:** verify a concrete non-trivial witness satisfies
   every precondition so the theorem cannot hold vacuously.
3. **Exact-File Pinning:** compute the 64-character lowercase SHA-256 digest of
   the exact target file and record `TargetApprovalBinding(target_path, sha256)`.
4. **Downstream Invalidation Rule:** any subsequent byte change to the pinned
   target file MUST trigger `invalidate_on_target_change(target_path, new_sha256)`,
   automatically marking Lean replay, independent audit, didactic review, and
   human publication approval `invalidated`.

## Guardrails
- Never approve a statement by summary or memory; always pin exact file bytes.
- Never reuse an approval digest across edited revisions.
