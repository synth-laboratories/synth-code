"""Present the v0.0.3 GEPA experiment, gepa-ai frontier and AR run views."""

from __future__ import annotations

from enum import StrEnum

from synth_code.labels import said_words
from synth_code.views import PAIR_SEPARATOR, Card, Pill, Table, TableRow, pair_cursor

__all__ = [
    "PAIR_SEPARATOR",
    "VIEWS",
    "CaseOutcome",
    "CompareCode",
    "CompareError",
    "case_compare",
    "pair_key",
    "present",
]

# A case-compare selection is one candidate id (compared against its parent, else the
# seed) or a pair cursor ``<left>|<right>`` (``synth_code.views.pair_cursor``, set by the
# source view's compare anchor) to compare any two candidates. Candidate ids never hold ``|``.
_TRIAL_KEY_CHARS = 95


class CompareCode(StrEnum):
    UNKNOWN_CANDIDATE = "hillclimb_compare_unknown_candidate"
    SAME_CANDIDATE = "hillclimb_compare_same_candidate"
    INVALID_PAIR = "hillclimb_compare_invalid_pair"


COMPARE_WORDS = {
    CompareCode.UNKNOWN_CANDIDATE: "No such candidate",
    CompareCode.SAME_CANDIDATE: "The same candidate twice",
    CompareCode.INVALID_PAIR: "Not a pair of candidates",
}


class CompareError(ValueError):
    def __init__(self, code: CompareCode, cause: str) -> None:
        super().__init__(f"{code.value}: hillclimb case compare: {cause}")
        self.code = code
        self.cause = cause


def pair_key(left: str, right: str) -> str:
    """The trial-cursor value that compares ``right`` against ``left``."""
    if PAIR_SEPARATOR in left or PAIR_SEPARATOR in right:
        raise CompareError(CompareCode.INVALID_PAIR, f"candidate ids hold {PAIR_SEPARATOR!r}")
    if left == right:
        raise CompareError(CompareCode.SAME_CANDIDATE, left)
    key = pair_cursor(left, right)
    if len(key) > _TRIAL_KEY_CHARS:
        raise CompareError(CompareCode.INVALID_PAIR, f"pair key exceeds {_TRIAL_KEY_CHARS} chars")
    return key


class CaseOutcome(StrEnum):
    GAIN = "gain"
    REGRESSION = "regression"
    SAME = "same"
    UNSCORED = "unscored"


def _score(value: object) -> float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _experiments(data: dict) -> Table:
    best = data.get("best")
    rows = sorted(
        data.get("candidates", ()),
        # Scored rows first, highest score first; unscored rows keep receipt order.
        key=lambda row: (_score(row.get("score")) is None, -(_score(row.get("score")) or 0.0)),
    )
    return Table(
        ("Candidate", "Decision", "Score", "Parents", "Frontier", "Evidence"),
        tuple(
            TableRow(
                (
                    f"{row['id']}{' ★' if row['id'] == best else ''}",
                    said_words(row["decision"]),
                    row.get("score"),
                    row.get("parents") or "—",
                    "yes" if row.get("frontier") else "",
                    said_words(row.get("reason") or row.get("evidence") or ""),
                ),
                row["id"],
            )
            for row in rows
        ),
    )


def _baseline(data: dict, selected: str) -> str | None:
    """The selected candidate's first parent, or the seed when it has none."""
    rows = {row["id"]: row for row in data.get("candidates", ())}
    parents = (rows.get(selected, {}).get("parents") or "").split(",")
    if parents[0]:
        return parents[0]
    seeds = [key for key, row in rows.items() if row["decision"] == "seed" and key != selected]
    return seeds[0] if seeds else None


def case_compare(data: dict, left: str, right: str) -> list[tuple[str, float | None, float | None, CaseOutcome, str | None]]:
    by_case: dict[str, dict[str, dict]] = {}
    for row in data.get("cases", ()):
        by_case.setdefault(row["case"], {})[row["candidate"]] = row
    compared = []
    for case, scores in by_case.items():
        if left not in scores and right not in scores:
            continue
        a = _score(scores.get(left, {}).get("score"))
        b = _score(scores.get(right, {}).get("score"))
        if a is None or b is None:
            outcome = CaseOutcome.UNSCORED
        elif b > a:
            outcome = CaseOutcome.GAIN
        elif b < a:
            outcome = CaseOutcome.REGRESSION
        else:
            outcome = CaseOutcome.SAME
        note = scores.get(right, {}).get("feedback") or scores.get(left, {}).get("feedback")
        compared.append((case, a, b, outcome, note))
    order = {CaseOutcome.REGRESSION: 0, CaseOutcome.GAIN: 1, CaseOutcome.UNSCORED: 2, CaseOutcome.SAME: 3}
    return sorted(compared, key=lambda item: (order[item[3]], item[0]))


_MARK = {
    CaseOutcome.GAIN: "▲ gain",
    CaseOutcome.REGRESSION: "▼ regression",
    CaseOutcome.SAME: "· same",
    CaseOutcome.UNSCORED: "? unscored",
}


def _pair(data: dict, selected: str | None) -> tuple[str | None, str | None]:
    """(baseline, candidate) for a selection: a pair key, one candidate, or the best."""
    if selected is None or PAIR_SEPARATOR not in selected:
        right = selected or data.get("best")
        return (_baseline(data, right) if right else None), right
    left, _, right = selected.partition(PAIR_SEPARATOR)
    if not left or not right:
        raise CompareError(CompareCode.INVALID_PAIR, repr(selected))
    pair_key(left, right)  # same-candidate, nested separator and trial-key length refusals
    known = {row["id"] for row in data.get("candidates", ())}
    for candidate in (left, right):
        if candidate not in known:
            raise CompareError(CompareCode.UNKNOWN_CANDIDATE, candidate)
    return left, right


def _compare(data: dict, selected: str | None) -> Table:
    try:
        left, right = _pair(data, selected)
    except CompareError as error:
        # A stale or malformed pair (a candidate gone after a refresh) shows its code in
        # the table instead of failing the whole view.
        return Table(
            ("Case", "baseline", "candidate", "Δ", "Evaluator feedback"),
            (TableRow(("—", None, None, "refused", f"{COMPARE_WORDS[error.code]}: {error.cause}")),),
        )
    headers = ("Case", left or "baseline", right or "candidate", "Δ", "Evaluator feedback")
    if right is None or left is None:
        return Table(headers, ())
    return Table(
        headers,
        tuple(
            TableRow((case, a, b, _MARK[outcome], note or "—"), case)
            for case, a, b, outcome, note in case_compare(data, left, right)
        ),
    )


def _noise(data: dict) -> Card:
    noise = data.get("noise") or {"state": "unmeasured"}
    if noise["state"] == "measured":
        lines = [
            f"Repeat noise: ±{noise['spread']:.3g} max spread",
            f"{noise['pairs']} repeated cases · {noise['samples']} samples · {noise['scope']}",
        ]
    else:
        lines = [f"Repeat noise: not measured · {noise.get('scope', 'no comparable repeats')}"]
    held = data.get("held_out")
    if held is not None:
        lines.append(
            f"Held-out paired ({held['split']}): {held['candidate']} vs {held['baseline']}"
            f" Δ {held['mean_delta']:+.3g} over {held['pairs']} pairs"
        )
    else:
        lines.append("Held-out paired: not sealed")
    return Card("Noise vs. held-out", tuple(lines))


def _frontier(data: dict) -> Table:
    rows = [row for row in data.get("candidates", ()) if row.get("frontier")]
    rows.sort(key=lambda row: -(_score(row.get("score")) or 0.0))
    return Table(
        ("Frontier", "Score", "Parents", "Iteration"),
        tuple(
            TableRow((row["id"], row.get("score"), row.get("parents") or "—", row.get("iteration")), row["id"])
            for row in rows
        ),
    )


def _ar_lanes(data: dict) -> Table:
    rows = [
        TableRow(
            (row["lane"], said_words(row["state"]), row.get("step"), row.get("score"), row.get("detail") or ""),
            row["lane"],
        )
        for row in data.get("lanes", ())
    ]
    for verdict in data.get("verdicts", ()):
        rows.append(TableRow((
            f"critic {verdict.get('reviewer') or ''}".strip(),
            verdict["verdict"],
            None,
            None,
            f"{verdict['policy']} · {said_words(verdict.get('reason') or '')}",
        )))
    for reply in data.get("replies", ()):
        rows.append(TableRow(("reply", "applied", None, None, reply)))
    return Table(("Lane", "State", "Step", "Score", "Detail"), tuple(rows))


_LANE_ORDER = ("active", "settled", "failed", "abandoned")


def _result_line(data: dict) -> str:
    # Pre-evidence frames can contain a champion without a qualifying receipt.
    return f"Result evidence · {data.get('result_evidence', 'unavailable')}"


def _ar_summary(data: dict) -> Card:
    counts: dict[str, int] = {}
    for row in data.get("lanes", ()):
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    champion = data.get("champion")
    pause = data.get("pause", "running")
    lines = (
        f"{data.get('mode', 'AR')} · {said_words(data.get('status') or 'no status')}",
        "Champion: " + (f"{champion} ({data.get('champion_score')})" if champion else "none promoted"),
        "Lanes: " + (" · ".join(f"{counts[state]} {said_words(state)}" for state in _LANE_ORDER if state in counts) or "none"),
        f"Critic verdicts: {len(data.get('verdicts', ()))} · replies applied: {len(data.get('replies', ()))}",
        "Budget: " + (f"paused ({data.get('pause_reason')})" if pause == "paused" else "running"),
        _result_line(data),
    )
    return Card("AR run", lines)


def _ar_single(data: dict) -> Card:
    """Open on what the run is testing now and what Temper decides next."""
    hypothesis = data.get("hypothesis")
    decisions = data.get("decisions") or ()
    lines = [
        f"Hypothesis ({data.get('hypothesis_lane')}): {hypothesis}" if hypothesis
        else "Hypothesis: none yet (seed only)",
        f"Next decision: {decisions[0]}" if decisions else "Next decision: none queued",
    ]
    lines.extend(f"Then: {decision}" for decision in decisions[1:])
    lines.extend(f"Blocker: {blocker}" for blocker in _run_blockers(data))
    champion = data.get("champion")
    lines.append("Champion: " + (f"{champion} ({data.get('champion_score')})" if champion else "none promoted"))
    lines.append(_result_line(data))
    return Card(f"{data.get('mode', 'AR')} · {said_words(data.get('status') or 'no status')}", tuple(lines))


def _run_blockers(data: dict) -> list[str]:
    """Run-wide holds: an operator/budget pause and critic rejections."""
    blockers = []
    if data.get("pause") == "paused":
        blockers.append(f"paused · {data.get('pause_reason') or 'no reason given'}")
    blockers.extend(
        f"critic rejected {verdict['policy']} · {said_words(verdict.get('reason') or '')}".rstrip(" ·")
        for verdict in data.get("verdicts", ())
        if verdict["verdict"] == "reject"
    )
    return blockers


_BLOCKING = frozenset({"failed", "abandoned"})


def _ar_swarm(data: dict) -> Table:
    """Lanes grouped by worker, each worker's blocker, then the run blockers and decision queue."""
    workers: dict[str, list[dict]] = {}
    for lane in data.get("lanes", ()):
        workers.setdefault(lane.get("worker") or lane["lane"], []).append(lane)
    rows = []
    for worker, lanes in workers.items():
        # Lanes arrive in event order; the newest step is the worker's current state.
        latest = max(enumerate(lanes), key=lambda item: (item[1].get("step") or 0, item[0]))[1]
        scores = [score for lane in lanes if (score := _score(lane.get("score"))) is not None]
        counts: dict[str, int] = {}
        for lane in lanes:
            counts[lane["state"]] = counts.get(lane["state"], 0) + 1
        rows.append(TableRow(
            (
                worker,
                " · ".join(f"{counts[state]} {said_words(state)}" for state in _LANE_ORDER if state in counts),
                f"{latest['lane']} {said_words(latest['state'])}",
                max(scores) if scores else None,
                said_words(latest.get("detail") or latest["state"]) if latest["state"] in _BLOCKING else "—",
            ),
            worker,
        ))
    for blocker in _run_blockers(data):
        rows.append(TableRow(("run", "", "blocked", None, blocker)))
    for index, decision in enumerate(data.get("decisions") or (), start=1):
        rows.append(TableRow((f"queue {index}", "", "next" if index == 1 else "queued", None, decision)))
    return Table(("Worker", "Lanes", "Latest", "Best", "Blocker · decision"), tuple(rows))


def _temper_strip(data: dict) -> Pill:
    strip = data.get("temper")
    if strip is None:
        return Pill("Temper · no transitions", "unknown")

    def value(key: str) -> object:
        return strip.get(key, "?")

    return Pill(
        f"Temper {said_words(strip['phase'])} · {value('dispatched')} dispatched / {value('settled')} settled"
        f" · {value('active')} active · epoch {value('control_epoch')}",
        strip["phase"],
    )


VIEWS = {
    "hillclimb-experiments": lambda data, selected: _experiments(data),
    "hillclimb-case-compare": _compare,
    "hillclimb-noise": lambda data, selected: _noise(data),
    "hillclimb-gepa-ai-frontier": lambda data, selected: _frontier(data),
    "hillclimb-ar-lanes": lambda data, selected: _ar_lanes(data),
    "hillclimb-ar-summary": lambda data, selected: _ar_summary(data),
    "hillclimb-temper-strip": lambda data, selected: _temper_strip(data),
    "hillclimb-ar-single": lambda data, selected: _ar_single(data),
    "hillclimb-ar-swarm": lambda data, selected: _ar_swarm(data),
}


def present(view: str, data: dict, selected: str | None) -> object:
    return VIEWS[view](data, selected)
