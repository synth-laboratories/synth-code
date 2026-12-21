---
name: econ
description: Optional first-party Econ pack for mathematical economics research, exact-target Lean proof verification, local MathML review, Rune 5-stage tutoring, and publication gating.
audience: operator
---

The Econ pack (`synth_code_plugins/econ/`) is an optional, explicitly activated
first-party pack (`activation = "explicit"`). Zero credentials are required to
browse public benchmark results, bring a new economic or mathematical question,
or resume a local `0o600` research session.

A Synth Econ project is a private, revisioned record. Use `synth-econ explore`
for the published catalog, `bring` for a new question, and `resume` for the
current files, checkpoint, and review status. For a live visual session, the
owner can open the project with `synth-code econ` in an enabled run. The native
Glyph surface stays interactive alongside private evidence and the 5-stage Rune
tutor. Without a project argument, the terminal opens the project picker. Keep
private documents, transcript text, and reader capabilities out of the shared
source feed and logs. Install the workflow skills with `synth-econ skills`, then
choose the skill that matches the next deliverable.

## Views (`views.toml` & live studio)
- **`research` / `econ-research`** — question intake, novelty matrix, zero-credential
  public results explorer, and assumption/counterexample tracker.
- **`proof_review` / `econ-proof-review` / `econ-arrivals`** — exact-file SHA-256
  target approval binding, isolated Lean replay status (`compiled_only` vs
  `semantically_verified`), independent economic and mathematical audit log,
  interactive queue/curve witness inspector, and downstream invalidation graph.
- **`learn_publish` / `econ-learn-publish`** — portable zero-CDN local LaTeX-to-MathML
  reader, one-page explanation, manuscript diff/change log, 5-stage didactic review
  checklist (`provisional_understanding`), `timed_credit` attribution, and explicit
  `human_approved` publication gates.

## Five-Way Trust Separation (Non-Negotiable)
1. `compilation` (`pending | compiled_only | failed`) — Lean/LaTeX compilation
   only; **never** implies semantic truth or publication approval.
2. `semantic_verification` — independent economic and mathematical audit bound
   to the exact approved target SHA-256.
3. `provisional_understanding` — 5-stage didactic teach-back and counterfactual
   review (never counts as benchmark verification).
4. `timed_credit` — explicit contributor timed-credit record tracked separately
   from mathematical truth.
5. `human_publication_approval` — explicit human publication sign-off bound to
   the exact target SHA-256 and automatically invalidated on any target edit.

## Workflow Skills (`skills/`)
| Work | Installable Skill (`skills/econ-*/SKILL.md`) | Reference Guide (`skills/*.md`) |
| --- | --- | --- |
| Source claim, related work and novelty | `econ-intake` | `skills/intake_novelty.md` |
| Resumable natural-language argument | `econ-solve` | `skills/resumable_nl.md` |
| Approved Lean target | `econ-statement` | `skills/statement_review.md` |
| Proof and isolated replay | `econ-formalize` | `skills/lean_formalization.md` |
| Economic and mathematical audit | `econ-review` | `skills/independent_audit.md` |
| Explanation and manuscript | `econ-explain` | `skills/manuscript_explanation.md` |
| Private teach-back and revision | `econ-teach` | `skills/didactic_review.md` |
| Local archive and submission preview | `econ-submit` | `skills/submission_prep.md` |

Compilation, approved-target replay, model correspondence, reader understanding,
original timed scoring, and human release approval have distinct evidence. Use
the current revision in each write. Preserve the exact inputs of previous
decisions.

## Surface Orchestration (`panels.lua`)
`panels.lua` defines portable cross-host scenes (`econ.research`,
`econ.proof_review`, `econ.learn_publish`), SEP-3415 `mcp:econ/lean.compiled`
handling (strictly setting `compiled_only`), and `econ.target_changed`
downstream invalidation without ever promoting privileged trust states.
