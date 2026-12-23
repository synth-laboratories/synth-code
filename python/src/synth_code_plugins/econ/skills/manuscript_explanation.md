---
name: econ-manuscript-explanation
title: One-Page Explanation & Manuscript Drafting
stage: 6
view: learn_publish
requires_credentials: false
trust_boundary: unverified
description: Draft a concise one-page intuitive explanation and structured manuscript rendered through the portable zero-CDN local LaTeX-to-MathML reader.
---

# 6. One-Page Explanation & Manuscript Drafting

## Purpose
Produce both a crisp one-page economic intuition summary and a clean manuscript
draft that renders math locally via native MathML (`math_reader.py`) with zero
external CDN dependencies and strict HTML sanitization.

## Required Sections
1. **One-Page Explanation:** economic motivation, key mechanism, theorem in
   plain language, tight numerical example (e.g., symmetric Cournot duopoly
   $q^* = \frac{a - c}{3b}$), and where the result breaks if an assumption fails.
2. **Formal Manuscript Body:** clean LaTeX inline (`$...$`, `\(...\)`) and
   display (`$$...$$`, `\[...\]`) equations rendered via `render_markdown_math`.
3. **Change Log & Diff:** record every revision relative to the pinned target
   statement; if a manuscript edit modifies the theorem statement itself, fire
   `econ.target_changed` to invalidate downstream checks.

## Guardrails
- Zero external script, font, or CDN URLs in rendered HTML/MathML output.
- All user-supplied prose is HTML-escaped so rendered views cannot execute
  embedded scripts.
