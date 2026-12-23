---
name: econ-independent-audit
title: Independent Economic & Mathematical Audit
stage: 5
view: proof_review
requires_credentials: false
trust_boundary: semantically_verified
description: Conduct an independent economic and mathematical audit checking for model-mismatch risks, vacuous definitions, boundary failures, and hidden assumptions against the pinned target SHA-256.
---

# 5. Independent Economic & Mathematical Audit

## Purpose
Separately evaluate whether the pinned theorem and its compiled proof actually
establish the intended economic claim without model mismatch, degenerate
witnesses, or unstated assumptions.

## Audit Protocol
1. **Independence Requirement:** the audit must be performed independently from
   compilation (`independent = True`). Compilation output alone is refused.
2. **Witness & Boundary Inspection:** construct a `WitnessInspectionCard` with
   concrete parameter values, boundary checks (e.g., interiority, feasibility,
   stability margin $\rho < 1$), and explicit `ModelMismatchRisk` flags.
3. **Model-Mismatch Screen:** explicitly test for:
   - definition drift between informal prose and formal Lean definitions,
   - vacuous or degenerate parameter regimes,
   - boundary discretization or timing mismatches in dynamic models,
   - unstated regularity, integrability, or equilibrium-selection assumptions.
4. **Ledger Update:** record `semantic_verification` bound to the exact
   `target_sha256`. Any edit to the target file immediately invalidates the
   audit.

## Guardrails
- Passing semantic verification still NEVER auto-grants `human_approved`
  publication approval.
- Unresolved critical `ModelMismatchRisk` items MUST block a passing audit.
