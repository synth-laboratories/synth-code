---
name: tracepress
description: Diagnose failed agent runs from saved traces and jump to cited steps.
audience: operator
---

# TracePress failure diagnosis

Enable the explicit `tracepress` pack to diagnose failed agent runs from saved traces and jump straight to the offending step. Native run grades are read-only and never overwritten by TracePress findings.

## Supported saved trace formats

- **Synth Code eval bundles** (`synth-code.trace-bundle/v1`: `traces/<role>.atif.json`, `facts/timeline.jsonl`) and raw journal JSONL.
- **Harbor job directories** (`result.json`, `<trial>/result.json`, `<trial>/trajectory.json`, `<trial>/agent/trajectory.json`, `<trial>/verifier/*.txt`).
- **ATIF trajectories** (`ATIF-v1.x` JSON files with `steps`).
- **Session and rollout streams** (JSONL / NDJSON including Claude Code, Codex, and Glyph `synth.trace-stream-event.v2`).
- **TracePress span exports** (`tracepress-spans` JSON keeping unmeasured durations as unavailable rather than zero).

## Workflow for Core and Visualizer

1. **Declare explicit scope and limits** before running analysis (`root_dir`, target paths, `AnalysisLimits`, optional `--cache-dir`). Never follow symlinks or read outside `root_dir`.
2. **Analyze saved runs**:
   - CLI: `python -m synth_code_plugins.tracepress analyze <path> --root <dir> [--cache-dir <dir>] [--format json|text|glyph]`
   - Python: `analyze_traces(scope, cache_dir=...)`
   - Reruns on unchanged trace digests reuse the cache when `prompt_version`, `model`, `provider_route`, and limits match.
3. **Inspect missing or stale data first**: check `coverage[].status` (`fresh`, `stale`, `missing`, `corrupt`, `oversized`). Do not treat missing sources or `None` usage/duration fields as zero.
4. **Jump directly to evidence**: add `--open-finding 1` to `analyze` to include the first finding’s verified step in the same command. Every finding carries a verified `step_ref` (`trace_path`, `run_id`, `trial_id`, `episode_id`, `step_index`, `event_id`, `line_number`, `byte_offset`). Never cite an uncited claim. Open the step with:
   - CLI: `python -m synth_code_plugins.tracepress open-step --root <dir> --trace-path <rel> --step-index <i> --line-number <l> --byte-offset <o> --context-window 2`
   - Python: `open_step(finding.step_ref, root_dir=..., context_window=2)`
5. **Diff failed vs healthy runs**: run `compare <failed> <healthy> --root <dir>` (or `compare_traces`) to pinpoint the earliest divergence step and reward delta.
6. **Project to Glyph, TUI, and Rex**: use `build_glyph_payload(report, glyph_active=...)` for panel payloads (degrades cleanly to plain text when Glyph is inactive) or mount `tracepress-overview`, `tracepress-findings`, and `tracepress-pill` via `source-feed tracepress --endpoint <snapshot.json>`.

## Failure categories

- `tool_error_loop`: 3+ repeated tool failures on the same tool or consecutive failing tool calls.
- `timeout_deadline`: timeout, deadline exceeded, exit code `124`, or HTTP `504`.
- `credential_quota`: auth/permission refusal (`401`/`403`), rate limit (`429`), quota, or budget exhaustion.
- `reward_regression`: sharp drop in measured reward or paired candidate grade below baseline.
- `malformed_output`: parse/schema failure or empty non-tool assistant response.
- `assertion_exit_failure`: non-zero exit code, traceback, assertion, or verifier/grader error.
- `truncation_context_cap`: token/context limit or horizon truncation (`length`, `max_tokens`, `max_steps`).

## Policy constraints

- **No OpenRouter**: route any model-driven pass through the Synth Code provider path; `openrouter` routes and model prefixes are refused.
- **Redact secrets**: keep `redact=True` (default) on all exported reports and `open_step` windows.
- **Distinguish provenance**: report every finding with its `provenance` (`deterministic_rule` or `model_finding`) alongside the unmodified `native_grade`.
