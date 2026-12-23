---
name: econ-intake-novelty
title: Intake & Novelty Check
stage: 1
view: research
requires_credentials: false
trust_boundary: unverified
description: Capture an economic or mathematical question, enumerate explicit model primitives, and run a structured novelty and related-results check without requiring credentials.
---

# 1. Intake & Novelty Check

## Purpose
Turn a raw economic or mathematical research question into a bounded problem
statement with explicit primitives, domain assumptions, and a novelty comparison
against known public benchmark results.

## Zero-Credential Entry
- Works fully offline with zero API keys or external credentials.
- Users may browse public benchmark results (e.g., Cournot duopoly uniqueness,
  Rubinstein alternating-offers bargaining, M/M/1 queue stability, Vickrey
  dominant-strategy bidding) or open a new session with `bring_question(...)`.

## Required Outputs
1. **Normalized Question Card:** economic setting, agent set, choice variables,
   payoff or objective functions, equilibrium concept, and candidate theorem.
2. **Explicit Assumptions Ledger:** separate regularity conditions (e.g.,
   concavity, interiority, $\rho = \lambda / \mu < 1$) from substantive economic
   hypotheses.
3. **Novelty Matrix:** classify each sub-claim as `known`, `extension`, or
   `open_conjecture`, linking prior public results and candidate counterexamples.
4. **Resumable Session Handle:** persist the session under `0o600` permissions
   so subsequent stages resume deterministically.

## Guardrails
- Never mark an unproved conjecture as verified or approved.
- Surface candidate counterexamples early before spending formalization effort.
