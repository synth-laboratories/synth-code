---
name: econ-resumable-nl
title: Resumable Natural-Language Derivation & Proof
stage: 2
view: research
requires_credentials: false
trust_boundary: unverified
description: Develop a structured, checkpointed natural-language derivation or proof that can be paused, resumed from 0o600 local state, and inspected lemma by lemma.
---

# 2. Resumable Natural-Language Derivation & Proof

## Purpose
Construct a complete, modular natural-language proof with explicit lemmas,
boundary checks, and dependency links so work can pause and resume cleanly
across turns without losing intermediate reasoning.

## Workflow
1. **Resume or Initialize:** load the `0o600` session record and inspect prior
   lemmas, open gaps, and recorded counterexample tests.
2. **Decompose into Lemmas:** state each lemma with explicit inputs, domain
   constraints, and conclusion (e.g., showing best-response contraction
   $q_i^*(q_{-i}) = \frac{a - c - b q_{-i}}{2b}$ before proving uniqueness).
3. **Boundary & Degenerate Case Checks:** verify edge cases (zero marginal cost,
   corner solutions, discount factor $\delta \to 1$, queue load $\rho \to 1^-$).
4. **Checkpoint State:** save structured proof progress, open obligations, and
   unresolved questions back to the resumable session store.

## Guardrails
- Mark every unresolved step explicitly as `open_gap`; never paper over a step
  with "obviously" or "similarly".
- Natural-language derivations remain `unverified` until exact-target pinning
  and independent audit are completed.
