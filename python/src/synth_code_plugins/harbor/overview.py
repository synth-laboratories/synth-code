"""Width-aware harbor-overview card layout for 48, 80, and 96+ column panes."""

from __future__ import annotations

from synth_code.cells import cell_width, fit_cells, sanitize_text, wrap_cells
from synth_code.harbor_runtime_projection import runtime_progress
from synth_code.labels import said_words
from synth_code.views.model import Style

from synth_code_plugins._sdk.research_overview import (
    completion,
    field,
    heading,
    observation,
    value,
)

__all__ = ["layout"]

_WIDE_COLUMNS = 72
_UNIT_SCORE_LOW = 0.0
_UNIT_SCORE_HIGH = 1.0
_MAX_REASON_LINES = 3


def _fit_field(label: str, content: str, width: int) -> tuple[str, Style, None]:
    prefix = f"{label}  "
    budget = max(0, width - cell_width(prefix))
    return f"{prefix}{fit_cells(sanitize_text(content), budget)}", Style.NORMAL, None


def _is_unit_score(number: float) -> bool:
    return _UNIT_SCORE_LOW <= number <= _UNIT_SCORE_HIGH


def _fmt_number(raw: int | float) -> str:
    return f"{raw * 100:.2f}%" if _is_unit_score(raw) else f"{raw:.4g}"


def _fmt_multi_score(scores: dict) -> str:
    parts = [f"{sanitize_text(str(key))} {_fmt_number(val)}" for key, val in scores.items() if type(val) in (int, float)]
    return " · ".join(parts) if parts else "not measured"


def _fmt_score(quantity: object) -> str:
    if not isinstance(quantity, dict):
        return "not measured"
    kind = quantity.get("kind")
    if kind == "measured":
        return _fmt_number(quantity["value"])
    if kind == "multi_score" and isinstance(quantity.get("scores"), dict) and quantity["scores"]:
        return _fmt_multi_score(quantity["scores"])
    return "not measured"


_INCOMPARABLE_LABELS: dict[str, tuple[str, str]] = {
    "policy_digest_missing": ("digest missing", "no digest"),
    "sealed_policy_digest_missing": ("sealed digest missing", "no digest"),
    "policy_digest_mismatch": ("policy mismatch", "diff policy"),
    "metric_mismatch": ("metric mismatch", "diff metric"),
    "scale_mismatch": ("scale mismatch", "diff scale"),
    "multi_score_not_scalar": ("multi-score", "multi-score"),
}


def _policy_digests_match(sealed: object, check: object) -> bool:
    if not isinstance(sealed, dict) or not isinstance(check, dict):
        return False
    sealed_sha = sealed.get("policy_sha256")
    check_sha = check.get("policy_sha256")
    return isinstance(sealed_sha, str) and bool(sealed_sha) and sealed_sha == check_sha


def _worlds_suffix(gap_entry: dict, *, wide: bool) -> str:
    pub_w = gap_entry.get("public_worlds")
    sealed_w = gap_entry.get("sealed_worlds")
    if pub_w is None or sealed_w is None:
        return ""
    return f" ({pub_w} vs {sealed_w} worlds)" if wide else f" ({pub_w}w vs {sealed_w}w)"


def _fmt_gap(
    gap_entry: dict,
    sealed: object,
    check: object,
    *,
    wide: bool,
) -> str:
    sealed_score = sealed.get("score") if isinstance(sealed, dict) else None
    public_score = check.get("score") if isinstance(check, dict) else None
    disposition = gap_entry.get("disposition")
    diff_q = gap_entry.get("public_minus_sealed", {})
    if disposition == "incomparable":
        reason = str(gap_entry.get("reason") or "incomparable")
        long_lbl, short_lbl = _INCOMPARABLE_LABELS.get(reason, (reason, reason))
        return f"incomparable · {long_lbl if wide else short_lbl}{_worlds_suffix(gap_entry, wide=wide)}"
    if diff_q.get("kind") != "measured":
        return "not measured"
    # Never render a numeric subtraction when policy digests are absent or differ, including pre-fix facts.
    if not _policy_digests_match(sealed, check):
        reason = "policy_digest_mismatch" if (isinstance(sealed, dict) and sealed.get("policy_sha256") and isinstance(check, dict) and check.get("policy_sha256")) else "policy_digest_missing"
        long_lbl, short_lbl = _INCOMPARABLE_LABELS[reason]
        return f"incomparable · {long_lbl if wide else short_lbl}{_worlds_suffix(gap_entry, wide=wide)}"
    diff = diff_q["value"]
    unit_scale = (
        isinstance(sealed_score, dict)
        and sealed_score.get("kind") == "measured"
        and _is_unit_score(sealed_score["value"])
        and isinstance(public_score, dict)
        and public_score.get("kind") == "measured"
        and _is_unit_score(public_score["value"])
    )
    if unit_scale:
        delta = f"{diff * 100:+.2f} pp" if wide else f"{diff * 100:+.2f}pp"
    else:
        delta = f"{diff:+.4g}"
    return f"{delta}{_worlds_suffix(gap_entry, wide=wide)}"


def _fmt_seconds(quantity: object) -> str:
    if not isinstance(quantity, dict) or quantity.get("kind") != "measured":
        return "not measured"
    return f"{quantity['value']:.2f}s"


def _fmt_tokens(quantity: object) -> str:
    if not isinstance(quantity, dict) or quantity.get("kind") != "measured":
        return "not measured"
    return f"{quantity['value']:,}"


def _fmt_usd(quantity: object, *, missing: str = "not reported by Harbor", wide: bool = True) -> str:
    if not isinstance(quantity, dict):
        return missing
    kind = quantity.get("kind")
    if kind == "measured":
        return f"${quantity['value']:.2f}"
    if kind == "estimated":
        suffix = " (estimated)" if wide else " est"
        return f"${quantity['value']:.2f}{suffix}"
    return missing


def _fmt_age(seconds: object) -> str:
    if type(seconds) not in (int, float) or seconds < 0:
        return "not measured"
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s ago"
    minutes, rem = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes}m {rem}s ago"
    hours, rem_min = divmod(minutes, 60)
    return f"{hours}h {rem_min}m ago"


def _fmt_aggregates(aggregates: dict, width: int) -> str | None:
    prefix_cells = cell_width("Metrics  ")
    budget = width - prefix_cells
    if budget <= 0:
        return None
    items = [(k, f"{v:.4g}" if isinstance(v, float) else str(v)) for k, v in aggregates.items()]
    chosen: list[str] = []
    for index, (key, rendered) in enumerate(items):
        token = f"{key} {rendered}"
        remaining = len(items) - index - 1
        suffix = f" (+{remaining})" if remaining > 0 else ""
        candidate = " · ".join((*chosen, token)) + suffix
        if cell_width(candidate) <= budget:
            chosen.append(token)
        else:
            break
    if not chosen:
        return None
    leftover = len(items) - len(chosen)
    line = " · ".join(chosen)
    return f"{line} (+{leftover})" if leftover > 0 else line


def _yield_timing(timing: dict, width: int, wide: bool):
    total = _fmt_seconds(timing.get("total_s"))
    authoring = _fmt_seconds(timing.get("authoring_s"))
    grading = _fmt_seconds(timing.get("grading_s"))
    single = (
        f"Timing  total {total} · authoring {authoring} · grading {grading}"
        if wide
        else f"Time  {total} · auth {authoring} · grade {grading}"
    )
    if cell_width(single) <= width:
        yield single, Style.NORMAL, None
        return
    yield _fit_field("Time", total, width)
    pair = f"Auth  {authoring} · Grade  {grading}"
    if cell_width(pair) <= width:
        yield pair, Style.NORMAL, None
        return
    yield _fit_field("Auth", authoring, width)
    yield _fit_field("Grade", grading, width)


def _yield_usage(usage: dict, width: int, wide: bool):
    inp = _fmt_tokens(usage.get("n_input_tokens"))
    out = _fmt_tokens(usage.get("n_output_tokens"))
    cache = _fmt_tokens(usage.get("n_cache_tokens"))
    source = str(usage.get("source") or "harbor_result")
    single = f"Tokens  in {inp} · out {out} · cache {cache} ({source})"
    if wide and cell_width(single) <= width:
        yield single, Style.NORMAL, None
        return
    first = f"Tokens  in {inp} · out {out}"
    if cell_width(first) <= width:
        yield first, Style.NORMAL, None
    else:
        yield _fit_field("Tokens in", inp, width)
        yield _fit_field("Tokens out", out, width)
    second = f"Cache  {cache} · {source}"
    if cell_width(second) <= width:
        yield second, Style.NORMAL, None
    else:
        yield _fit_field("Cache", cache, width)
        yield _fit_field("Usage src", source, width)


def _yield_cost(cost: dict, width: int, wide: bool):
    reported_q = cost.get("reported_usd")
    estimated_q = cost.get("estimated_usd")
    if (
        isinstance(estimated_q, dict)
        and estimated_q.get("kind") == "estimated"
        and not (isinstance(reported_q, dict) and reported_q.get("kind") == "measured")
    ):
        est_text = _fmt_usd(estimated_q, wide=wide)
        reported = f"{est_text} · reported: not reported by Harbor" if wide else est_text
    else:
        reported = _fmt_usd(reported_q, missing="not reported by Harbor", wide=wide)
        if isinstance(estimated_q, dict) and estimated_q.get("kind") == "estimated":
            reported = f"{reported} · est ${estimated_q['value']:.2f}"
    has_inc = "expected_incremental_usd" in cost or "cap_incremental_usd" in cost
    if not has_inc:
        yield _fit_field("Cost", reported, width)
        return
    exp = _fmt_usd(cost.get("expected_incremental_usd"), missing="not measured", wide=wide)
    cap = _fmt_usd(cost.get("cap_incremental_usd"), missing="not measured", wide=wide)
    combined = f"Cost  {reported} · expected incremental {exp} · cap incremental {cap}"
    if wide and cell_width(combined) <= width:
        yield combined, Style.NORMAL, None
        return
    yield _fit_field("Cost", reported, width)
    inc = f"Incremental  expected {exp} · cap {cap}" if wide else f"Incremental  exp {exp} · cap {cap}"
    if cell_width(inc) <= width:
        yield inc, Style.NORMAL, None
    else:
        yield _fit_field("Exp incremental", exp, width)
        yield _fit_field("Cap incremental", cap, width)


def _yield_ungraded(disposition: str, reason: object, width: int):
    base = "not graded · invalid policy" if disposition == "invalid_policy" else "not graded"
    clean_reason = sanitize_text(said_words(str(reason))).strip() if reason else ""
    single = f"Sealed  {base}: {clean_reason}" if clean_reason else f"Sealed  {base}"
    if cell_width(single) <= width:
        yield single, Style.WARNING, None
        return
    sealed_line = _fit_field("Sealed", base, width)
    yield sealed_line[0], Style.WARNING, None
    if clean_reason:
        for line in wrap_cells(f"Reason  {clean_reason}", width)[:_MAX_REASON_LINES]:
            yield line, Style.WARNING, None


def _yield_public_checks(checks: dict, width: int, wide: bool):
    count = checks.get("count", 0)
    omitted = checks.get("omitted_count", 0)
    worlds = checks.get("worlds_per_check")
    provenance = checks.get("provenance")
    prov_tag = (
        "self-reported"
        if provenance in (None, "agent_workspace_self_reported")
        else sanitize_text(str(provenance))
    )
    if wide:
        world_text = f"of {worlds} worlds" if worlds is not None else "mixed worlds"
        omit_text = f" · {omitted} omitted" if omitted else ""
        base_line = f"Public checks  {count} checks {world_text}{omit_text}"
    else:
        world_text = f"{worlds}w" if worlds is not None else "mixed w"
        omit_text = f" (+{omitted} omit)" if omitted else ""
        base_line = f"Checks  {count}{omit_text} · {world_text}"
    tagged = f"{base_line} · {prov_tag}"
    if cell_width(tagged) <= width:
        yield tagged, Style.NORMAL, None
    else:
        yield (base_line if cell_width(base_line) <= width else fit_cells(base_line, width)), Style.NORMAL, None
        yield _fit_field("Check source", prov_tag, width)
    inspected = checks.get("inspected_range")
    range_tag = (
        f" [#{inspected[0]}-#{inspected[1]}]"
        if omitted and isinstance(inspected, list) and len(inspected) == 2
        else ""
    )
    for label, key in (("Latest", "latest"), ("Best  ", "best")):
        entry = checks.get(key)
        if not isinstance(entry, dict):
            continue
        score = _fmt_score(entry.get("score"))
        name = entry.get("name") or f"public check {entry.get('check_number')}"
        entry_w = entry.get("worlds")
        detail = (
            f"{score} · {name} ({entry_w} worlds){range_tag}"
            if wide
            else f"{score} ({name}, {entry_w}w){range_tag}"
        )
        full = f"{label}  {detail}"
        if cell_width(full) <= width:
            yield full, Style.NORMAL, None
        else:
            compact = f"{label.strip()}  {score} · #{entry.get('check_number')} ({entry_w}w){range_tag}"
            yield (compact if cell_width(compact) <= width else fit_cells(compact, width)), Style.NORMAL, None
    invalid_count = checks.get("invalid_count", 0)
    if isinstance(invalid_count, int) and invalid_count > 0:
        errors = checks.get("errors") if isinstance(checks.get("errors"), list) else []
        first_cause = errors[0].get("cause") if errors and isinstance(errors[0], dict) else None
        suffix = f" ({sanitize_text(str(first_cause))})" if first_cause else ""
        err_line = _fit_field("Check errors", f"{invalid_count} invalid{suffix}", width)
        yield err_line[0], Style.WARNING, None
    if checks.get("policy_digest_recorded") is False:
        yield _fit_field("Check policy", "digest not recorded", width)


def _yield_gap(gap: dict, sealed: dict | None, checks: dict | None, width: int, wide: bool):
    latest = gap.get("latest")
    best = gap.get("best")
    latest_check = checks.get("latest") if isinstance(checks, dict) else None
    best_check = checks.get("best") if isinstance(checks, dict) else None
    same = (
        isinstance(latest, dict)
        and isinstance(best, dict)
        and latest.get("disposition") == best.get("disposition")
        and latest.get("reason") == best.get("reason")
        and latest.get("public_minus_sealed") == best.get("public_minus_sealed")
        and latest.get("public_worlds") == best.get("public_worlds")
        and latest.get("sealed_worlds") == best.get("sealed_worlds")
    )
    if same and isinstance(latest, dict):
        label = "Gap (public - sealed)" if wide else "Gap"
        yield _fit_field(label, _fmt_gap(latest, sealed, latest_check, wide=wide), width)
        return
    if isinstance(latest, dict):
        label = "Gap latest (pub - sealed)" if wide else "Gap latest"
        yield _fit_field(label, _fmt_gap(latest, sealed, latest_check, wide=wide), width)
    if isinstance(best, dict):
        label = "Gap best (pub - sealed)" if wide else "Gap best"
        yield _fit_field(label, _fmt_gap(best, sealed, best_check, wide=wide), width)


def _yield_evidence(entry: dict, width: int, wide: bool):
    identity = entry.get("identity") or {}
    outcome = entry.get("outcome") or {}
    sealed = entry.get("sealed")
    checks = entry.get("public_checks")
    gap = entry.get("public_vs_sealed")
    label = identity.get("trial_name") or identity.get("id") or entry.get("attempt_id", "—")
    yield _fit_field("Trial", str(label), width)
    model_parts = [identity.get("model_name"), identity.get("reasoning_effort")]
    if wide and identity.get("agent_name"):
        model_parts.append(identity["agent_name"])
    model_line = " · ".join(str(part) for part in model_parts if part)
    if model_line:
        yield _fit_field("Model", model_line, width)
    exc_type = outcome.get("exception_type")
    disposition = sealed.get("grade_disposition") if isinstance(sealed, dict) else None
    if exc_type:
        yield _fit_field("Outcome", f"failed · {exc_type}", width)
        yield _fit_field("Reward", _fmt_score(outcome.get("reward")), width)
    elif isinstance(sealed, dict) and disposition in {"invalid_policy", "not_graded"}:
        yield from _yield_ungraded(disposition, sealed.get("grade_error"), width)
    elif isinstance(sealed, dict) and "score" in sealed:
        score = _fmt_score(sealed["score"])
        worlds = sealed.get("worlds")
        if worlds is not None:
            sealed_text = f"{score} on {worlds} worlds" if wide else f"{score} · {worlds}w"
        else:
            sealed_text = score
        yield _fit_field("Sealed", sealed_text, width)
    else:
        yield _fit_field("Reward", _fmt_score(outcome.get("reward")), width)
    if isinstance(checks, dict):
        yield from _yield_public_checks(checks, width, wide)
    if isinstance(gap, dict):
        yield from _yield_gap(gap, sealed, checks, width, wide)
    if isinstance(entry.get("timing"), dict):
        yield from _yield_timing(entry["timing"], width, wide)
    if isinstance(entry.get("usage"), dict):
        yield from _yield_usage(entry["usage"], width, wide)
    if isinstance(entry.get("cost"), dict):
        yield from _yield_cost(entry["cost"], width, wide)
    if isinstance(sealed, dict):
        policy_sha = sealed.get("policy_sha256")
        suite_sha = sealed.get("sealed_suite_sha256")
        if isinstance(policy_sha, str):
            yield _fit_field("Policy", policy_sha[:12], width)
        if isinstance(suite_sha, str):
            basis = sealed.get("sealed_suite_basis", "")
            short_basis = "file" if basis == "sealed_suite_file" else ("worlds" if basis == "world_set_digest" else basis)
            suffix = f" ({basis if wide else short_basis})" if basis else ""
            yield _fit_field("Suite", f"{suite_sha[:12]}{suffix}", width)
        aggregates = sealed.get("aggregates")
        if isinstance(aggregates, dict) and aggregates:
            rendered = _fmt_aggregates(aggregates, width)
            if rendered:
                yield field("Metrics", rendered)
        elif sealed.get("aggregates_omitted"):
            yield _fit_field("Metrics", f"{sealed['aggregates_omitted']} omitted", width)


def layout(data: dict, ctx):
    """Yield width-safe lines for the harbor-overview card."""
    width = ctx.columns
    wide = width >= _WIDE_COLUMNS
    title = str(data.get("job") or data.get("harbor_job_id") or "Verification")
    refusal = data.get("refusal")
    in_doubt = data.get("status") == "in_doubt" or isinstance(refusal, dict)
    evidence_list = data.get("evidence") if isinstance(data.get("evidence"), list) else []
    if ctx.rows == 1:
        if in_doubt:
            yield _fit_field("Harbor", "in doubt", width)
        elif len(evidence_list) == 1:
            entry = evidence_list[0]
            sealed = entry.get("sealed") or {}
            if sealed.get("grade_disposition") in {"invalid_policy", "not_graded"}:
                yield _fit_field("Harbor", "not graded", width)
            elif "score" in sealed:
                yield _fit_field("Harbor sealed", _fmt_score(sealed["score"]), width)
            else:
                yield _fit_field("Harbor reward", _fmt_score((entry.get("outcome") or {}).get("reward")), width)
        else:
            yield _fit_field("Harbor", said_words(str(data.get("status") or title)), width)
        return
    prefix = "◇ Harbor  ·  " if wide else "◇ Harbor · "
    yield heading(prefix + fit_cells(sanitize_text(title), max(0, width - cell_width(prefix))))

    source_health = data.get("source_health")
    if isinstance(source_health, str) and source_health and source_health != "connected":
        age = _fmt_age(data.get("last_read_age_s"))
        yield _fit_field("Health", f"{said_words(source_health)} · last read {age}", width)

    conflict = data.get("conflict")
    if isinstance(conflict, dict):
        c_code = sanitize_text(said_words(str(conflict.get("code") or "conflict")))
        c_cause = sanitize_text(str(conflict.get("cause") or ""))
        c_text = f"{c_code} · {c_cause}" if c_cause else c_code
        conflict_line = _fit_field("Conflict", c_text, width)
        yield conflict_line[0], Style.WARNING, None

    if in_doubt:
        yield field("State", "in doubt")
        if isinstance(refusal, dict):
            code = str(refusal.get("code") or "in_doubt")
            cause = str(refusal.get("cause") or "")
            yield _fit_field("Code", code, width)
            if cause:
                for line in wrap_cells(f"Cause  {cause}", width):
                    yield line, Style.ERROR, None
        return

    counts = data.get("counts") or {}
    progress = runtime_progress(counts) if counts else data
    yield field("Trials ended", completion(progress.get("completed"), progress.get("total"), width))
    yield field("Judged", value(data.get("judged")) + "   Errors  " + value(progress.get("errored")))
    evidence_by_id = {
        item["attempt_id"]: item for item in evidence_list if isinstance(item, dict) and "attempt_id" in item
    }
    yield heading("Reward   Trial state · ID")
    shown_evidence = False
    for trial in data.get("trials", ()):
        ev = evidence_by_id.get(trial["id"])
        identity = ev.get("identity", {}) if ev else {}
        display_id = identity.get("trial_name") or trial["id"]
        is_multi = ev is not None and (
            (ev.get("sealed") or {}).get("grade_disposition") == "multi_score"
            or ((ev.get("outcome") or {}).get("reward") or {}).get("kind") == "multi_score"
        )
        row_reward = (
            None
            if ev is not None
            and (ev.get("sealed") or {}).get("grade_disposition") not in (None, "measured")
            else trial.get("reward")
        )
        reward_cell = " multi" if is_multi else f"{value(row_reward):>6}"
        row_prefix = f"{reward_cell}   {said_words(trial['status'])} · "
        row_text = row_prefix + fit_cells(sanitize_text(str(display_id)), max(0, width - cell_width(row_prefix)))
        yield observation(trial, row_text, ctx.selected_key)
        if trial["id"] == ctx.selected_key:
            if ev is not None:
                yield from _yield_evidence(ev, width, wide)
                shown_evidence = True
            else:
                yield _fit_field("Trial", str(trial["id"]), width)
                yield _fit_field("Reward", value(trial.get("reward")), width)
    if not shown_evidence and ctx.selected_key is None and len(evidence_list) == 1:
        yield from _yield_evidence(evidence_list[0], width, wide)
    if data.get("evidence_omitted"):
        yield _fit_field("Evidence", f"{data['evidence_omitted']} trials omitted", width)
