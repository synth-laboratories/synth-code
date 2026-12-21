---
name: econ-submission-prep
title: Reproducibility, Attribution & Submission Package
stage: 8
view: learn_publish
requires_credentials: false
trust_boundary: human_approved
description: Assemble a clean submission package containing reproducibility metadata, timed-credit attribution, citations, corrections log, and explicit human publication approval bound to exact target SHA-256.
---

# 8. Submission Preparation & Publication Gate

## Purpose
Compile a complete, auditable submission bundle while keeping all five trust
layers visibly separated and verifying that explicit human publication approval
matches the exact current target SHA-256 digest.

## Required Package Artifacts
1. **Reproducibility Manifest:** pinned target path, exact SHA-256 digest,
   toolchain versions, isolated Lean replay receipt (`compiled_only`), and
   independent audit receipt (`semantically_verified`).
2. **Attribution & Timed Credit (`timed_credit`):** explicit record of human
   and tool contributions, timestamps, and credit attribution — tracked
   separately from mathematical verification.
3. **Citations & Corrections Log:** canonical references, errata history, and
   any prior invalidation events recorded by `VerificationLedger`.
4. **Explicit Human Publication Approval (`human_approved`):** named human
   approver, rationale, timestamp, and exact `target_sha256` match.

## Release Gate Invariants
- Refuse submission packaging if `stale == True` or if any downstream check was
  invalidated by a target edit.
- Refuse submission if `human_publication_approval.target_sha256` does not
  exactly equal the live file's SHA-256 digest.
- Never allow `compiled_only`, `provisional_understanding`, or `timed_credit`
  to stand in for `human_approved`.
