"""Synth Studio 0.0.3 view adapters for multi-seed comparisons and linked episode stepping.

Wraps ``synth_glyph.studio`` (``ir``, ``scrubber``, ``link``, ``filmstrip``, ``marks``,
``panels``, ``render``) lazily so imports remain safe on older ``synth-glyph`` releases,
returning an explicit :class:`StudioUnavailable` state whenever Studio 0.0.3 modules are
absent. Missing or unrecorded steps always remain explicit unavailable states, never ``0``.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from synth_code.labels import said_words
from synth_code.views import Style, StyledLine

from .eval_schemas import (
    MAX_EPISODE_STEPS_PER_LANE,
    EpisodeStep,
    _check_rollout_ref,
    _check_sha256,
    _check_step_text,
    episode_step_from_wire,
    validate_episode_steps,
)
from .specs import _achievement_coverage

__all__ = [
    "DOMAIN_MARK_KINDS",
    "STUDIO_MARK_KINDS",
    "STUDIO_VIEW_KINDS",
    "STUDIO_VIEW_SCHEMA",
    "SUPPORTED_MARK_KINDS",
    "AchievementDiffSummary",
    "AchievementSeedDiff",
    "AlignedStepPair",
    "StepHopReceipt",
    "StudioIntegrityError",
    "StudioStepController",
    "StudioUnavailable",
    "StudioViewFrame",
    "StudioViewKind",
    "achievement_sets_from_steps",
    "align_episode_steps",
    "compute_achievement_diff",
    "render_achievement_diff",
    "render_achievement_heatmap",
    "render_aligned_rollouts",
    "render_filmstrip_wall",
    "render_storyboard_view",
    "render_studio_mark",
    "render_studio_view_spec",
    "studio_available",
]

STUDIO_VIEW_SCHEMA = "synth.glyph-studio-view.v1"
STUDIO_VIEW_KINDS: frozenset[str] = frozenset({
    "achievement_diff",
    "aligned_rollouts",
    "step_scrubber",
    "filmstrip",
    "heatmap",
    "storyboard",
})
STUDIO_MARK_KINDS: frozenset[str] = frozenset({
    "spark_line",
    "thin_bar_list",
    "upset_matrix",
    "percentile",
    "kde_curve",
    "occluded_ridge",
    "density_beeswarm",
    "survival_km",
    "radial_chord",
    "alluvial_flow",
    "quantile_whiskers",
    "isolines",
})
DOMAIN_MARK_KINDS: frozenset[str] = frozenset({"craftax.terrain_map", "dspy.compile_span"})
SUPPORTED_MARK_KINDS: frozenset[str] = STUDIO_MARK_KINDS | DOMAIN_MARK_KINDS
_MAX_SEEDS = 64
_MAX_GRID_DIM = 32
_MAX_HOP_HISTORY = 512
_MAX_BEATS = 64
_ANSI_CHARS = ("\x1b", "\x9b", "\x9d")
_REQUIRED_SUBMODULES = ("ir", "scrubber", "link", "filmstrip", "marks", "panels", "render")


class StudioIntegrityError(ValueError):
    """Raised when aligned rollout steps violate run, reference, or digest pinning."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class StudioViewKind(StrEnum):
    """Supported ``synth_glyph.studio`` authored and mounted view kinds."""

    ACHIEVEMENT_DIFF = "achievement_diff"
    ALIGNED_ROLLOUTS = "aligned_rollouts"
    STEP_SCRUBBER = "step_scrubber"
    FILMSTRIP = "filmstrip"
    HEATMAP = "heatmap"
    STORYBOARD = "storyboard"


@dataclass(frozen=True, slots=True)
class _StudioBundle:
    ir: Any
    scrubber: Any
    link: Any
    filmstrip: Any
    marks: Any
    panels: Any
    render: Any


StudioLoader = Callable[[], _StudioBundle | None]


def _load_studio_modules() -> _StudioBundle | None:
    try:
        if importlib.util.find_spec("synth_glyph.studio") is None:
            return None
        for name in _REQUIRED_SUBMODULES:
            if importlib.util.find_spec(f"synth_glyph.studio.{name}") is None:
                return None
    except (ImportError, ModuleNotFoundError, ValueError):
        return None
    loaded = {name: importlib.import_module(f"synth_glyph.studio.{name}") for name in _REQUIRED_SUBMODULES}
    return _StudioBundle(**loaded)


def _resolve_studio(studio_loader: StudioLoader | None) -> _StudioBundle | None:
    loader = _load_studio_modules if studio_loader is None else studio_loader
    return loader()


def studio_available(*, studio_loader: StudioLoader | None = None) -> bool:
    """Return True when the full ``synth_glyph.studio`` 0.0.3 module set can be loaded."""
    return _resolve_studio(studio_loader) is not None


@dataclass(frozen=True, slots=True)
class StudioUnavailable:
    """Explicit unavailable outcome when ``synth_glyph.studio`` 0.0.3 is absent."""

    kind: str
    reason: str = "studio_unavailable"
    detail: str = "synth_glyph.studio unavailable"
    status: Literal["studio_unavailable"] = "studio_unavailable"
    run: str = ""
    seed: str = ""
    revision: int = 0

    def to_plain_lines(self, width: int = 80) -> tuple[str, ...]:
        cap = max(1, width)
        line = f"Unavailable · {said_words(self.reason)} · {said_words(self.kind)}"
        return (line[:cap],)


@dataclass(frozen=True, slots=True)
class StudioViewFrame:
    """Painted, serializable Studio scene frame paired with keyed plain/styled readback."""

    kind: StudioViewKind
    title: str
    run: str
    compare_run: str
    baseline_arm: str
    candidate_arm: str
    seed: str
    step: int | None
    revision: int
    badge: str
    status: str
    row_ids: tuple[str, ...]
    scene_json: str
    frame_ir: Mapping[str, Any]
    plain_lines: tuple[str, ...]
    styled_lines: tuple[StyledLine, ...]
    summary: Mapping[str, Any]
    receipt_sha256: str


@dataclass(frozen=True, slots=True)
class AchievementSeedDiff:
    """Per-seed achievement delta comparing candidate against baseline."""

    seed: str
    row_id: str
    gained: tuple[str, ...]
    lost: tuple[str, ...]
    available: bool
    unavailable_reason: str | None = None
    baseline_ref: str | None = None
    candidate_ref: str | None = None


@dataclass(frozen=True, slots=True)
class AchievementDiffSummary:
    """Aggregate and per-seed achievement diff across two compared arms or runs."""

    rows: tuple[AchievementSeedDiff, ...]
    gained_counts: Mapping[str, int]
    lost_counts: Mapping[str, int]
    total_gained: int
    total_lost: int
    measured_seeds: int
    unavailable_seeds: int
    divergent_seeds: tuple[str, ...]
    no_divergence: bool


@dataclass(frozen=True, slots=True)
class AlignedStepPair:
    """Baseline and candidate steps paired on one exact step index."""

    step: int
    baseline: EpisodeStep
    candidate: EpisodeStep
    diverged: bool
    divergence_reason: str | None


@dataclass(frozen=True, slots=True)
class StepHopReceipt:
    """Revision-bound provenance receipt emitted on every linked scrubber hop."""

    ok: bool
    action: str
    run: str
    compare_run: str
    seed: str
    step: int
    revision: int
    diverged: bool
    baseline: EpisodeStep
    candidate: EpisodeStep
    pane_revisions: Mapping[str, int]
    link_group: str
    reason: str = "ok"


def _clean_label(value: str, fallback: str = "", *, max_len: int = 128) -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = "".join(ch for ch in value if ch not in _ANSI_CHARS and ord(ch) >= 32 and not (127 <= ord(ch) <= 159))
    cleaned = cleaned.strip()[:max_len]
    return cleaned if cleaned else fallback


def _check_dims(width: int, height: int) -> tuple[int, int]:
    if type(width) is not int or type(height) is not int or not (20 <= width <= 512) or not (4 <= height <= 256):
        raise ValueError(f"invalid studio viewport dimensions: {width}x{height}")
    return width, height


def _frame_receipt(
    *,
    kind: StudioViewKind,
    run: str,
    compare_run: str,
    seed: str,
    step: int | None,
    revision: int,
    status: str,
    row_ids: Sequence[str],
    scene_json: str,
) -> str:
    basis = {
        "kind": kind.value,
        "run": run,
        "compare_run": compare_run,
        "seed": seed,
        "step": step,
        "revision": revision,
        "status": status,
        "row_ids": list(row_ids),
        "scene_sha256": hashlib.sha256(scene_json.encode("utf-8")).hexdigest(),
    }
    raw = json.dumps(basis, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _finalize_scene(
    studio: _StudioBundle,
    *,
    kind: StudioViewKind,
    title: str,
    run: str,
    compare_run: str,
    baseline_arm: str,
    candidate_arm: str,
    seed: str,
    step: int | None,
    revision: int,
    badge: str,
    status: str,
    row_ids: tuple[str, ...],
    root: Any,
    cursor: Any,
    styled_lines: tuple[StyledLine, ...],
    summary: Mapping[str, Any],
    width: int,
    height: int,
) -> StudioViewFrame:
    footer_left = _clean_label(f"run {run} | {baseline_arm} vs {candidate_arm}" + (f" | {seed}" if seed else ""), "studio")
    footer_right = _clean_label(f"rev {revision}" + (f" | step {step}" if step is not None else ""), "rev 0")
    scene = studio.ir.Scene(
        title=_clean_label(title, kind.value, max_len=96),
        tabs=(("studio", kind.value),),
        active_tab="studio",
        badge=_clean_label(badge, status.upper(), max_len=48),
        root=root,
        footer_left=footer_left,
        footer_right=footer_right,
        cursor=cursor,
    )
    scene_json = studio.ir.scene_to_json(scene)
    frame_ir = json.loads(scene_json)
    theme = studio.ir.get_theme("neutral-dark")
    buf, _, _ = studio.render.paint_buffer(scene, width, height, theme)
    plain_lines = tuple(line.rstrip() for line in buf.to_plain_lines())
    receipt = _frame_receipt(
        kind=kind,
        run=run,
        compare_run=compare_run,
        seed=seed,
        step=step,
        revision=revision,
        status=status,
        row_ids=row_ids,
        scene_json=scene_json,
    )
    return StudioViewFrame(
        kind=kind,
        title=_clean_label(title, kind.value, max_len=96),
        run=run,
        compare_run=compare_run,
        baseline_arm=baseline_arm,
        candidate_arm=candidate_arm,
        seed=seed,
        step=step,
        revision=revision,
        badge=badge,
        status=status,
        row_ids=row_ids,
        scene_json=scene_json,
        frame_ir=frame_ir,
        plain_lines=plain_lines,
        styled_lines=styled_lines,
        summary=dict(summary),
        receipt_sha256=receipt,
    )


def _lines_node(studio: _StudioBundle, rows: Sequence[tuple[str, Any, bool, str | None]], section_id: str) -> Any:
    span_rows = []
    targets = []
    for text_val, role, bold, row_key in rows:
        span_rows.append((studio.ir.TextSpan(_clean_label(text_val, "", max_len=240), role=role, bold=bold),))
        targets.append(None if row_key is None else studio.ir.RowTarget(section_id, row_key))
    if not span_rows:
        span_rows.append((studio.ir.TextSpan("Unavailable", role=studio.ir.SemanticRole.WARN),))
        targets.append(None)
    return studio.ir.LinesNode(rows=tuple(span_rows), row_targets=tuple(targets))


def achievement_sets_from_steps(steps: Sequence[EpisodeStep | Mapping[str, Any]]) -> dict[str, tuple[str, ...] | None]:
    """Fold per-seed unlocked sets from ``EpisodeStep`` items; unrecorded seeds map to ``None``."""
    grouped: dict[str, list[EpisodeStep]] = {}
    for raw in steps:
        item = raw if isinstance(raw, EpisodeStep) else episode_step_from_wire(dict(raw))
        grouped.setdefault(item.seed, []).append(item)
    if len(grouped) > _MAX_SEEDS:
        raise ValueError(f"seed count exceeds limit ({len(grouped)} > {_MAX_SEEDS})")
    result: dict[str, tuple[str, ...] | None] = {}
    for seed, items in sorted(grouped.items()):
        recorded = [st for st in items if st.achievements_available]
        if not recorded:
            result[seed] = None
        else:
            unlocked = sorted({name for st in recorded for name in st.unlocked})
            result[seed] = tuple(unlocked)
    return result


def _normalize_rollout_refs(
    rollout_refs: Mapping[int | str, Sequence[str]] | None,
) -> dict[str, tuple[str, str]]:
    if rollout_refs is None:
        return {}
    if not isinstance(rollout_refs, Mapping):
        raise ValueError("rollout_refs must be a mapping of seed to (baseline_ref, candidate_ref)")
    if len(rollout_refs) > _MAX_SEEDS:
        raise ValueError(f"rollout_refs exceeds limit ({len(rollout_refs)} > {_MAX_SEEDS})")
    normalized: dict[str, tuple[str, str]] = {}
    for raw_seed, raw_pair in rollout_refs.items():
        if type(raw_seed) is int:
            seed_key = str(raw_seed)
        elif type(raw_seed) is str and raw_seed:
            seed_key = _check_step_text(raw_seed, "rollout_refs.seed", 95)
        else:
            raise ValueError(f"rollout_refs seed key must be int or non-empty str, got {raw_seed!r}")
        if not isinstance(raw_pair, (tuple, list)) or len(raw_pair) != 2:
            raise ValueError(f"rollout_refs[{raw_seed!r}] must be a (baseline_ref, candidate_ref) pair")
        pair = (
            _check_rollout_ref(raw_pair[0], f"rollout_refs[{seed_key}][0]"),
            _check_rollout_ref(raw_pair[1], f"rollout_refs[{seed_key}][1]"),
        )
        if seed_key in normalized and normalized[seed_key] != pair:
            raise ValueError(f"conflicting rollout_refs entries for seed {seed_key!r}")
        normalized[seed_key] = pair
    return normalized


def _validate_lane_steps(
    steps: Sequence[EpisodeStep],
    *,
    role: str,
    expected_run: str,
    expected_seed: str,
    expected_ref: str | None,
    expected_sha256: str | None,
) -> None:
    if expected_ref is not None:
        _check_rollout_ref(expected_ref, f"expected_{role}_ref")
    if expected_sha256 is not None:
        _check_sha256(expected_sha256, f"expected_{role}_sha256")
    if not steps and (expected_ref is not None or expected_sha256 is not None):
        raise StudioIntegrityError(
            "rollout_reference_mismatch",
            f"{role} steps are empty but rollout pinning was requested",
        )
    seen_sha: str | None = None
    for item in steps:
        if item.seed != expected_seed:
            raise ValueError(f"step seed {item.seed!r} does not match requested seed {expected_seed!r}")
        if item.run != expected_run:
            raise StudioIntegrityError(
                "rollout_run_mismatch",
                f"{role} step {item.step} run {item.run!r} does not match expected run {expected_run!r}",
            )
        if expected_ref is not None and item.rollout_ref != expected_ref:
            raise StudioIntegrityError(
                "rollout_reference_mismatch",
                f"{role} step {item.step} rollout_ref {item.rollout_ref!r} does not match expected {expected_ref!r}",
            )
        if expected_sha256 is not None and item.rollout_sha256 != expected_sha256:
            raise StudioIntegrityError(
                "rollout_digest_mismatch",
                f"{role} step {item.step} rollout_sha256 {item.rollout_sha256!r} does not match expected {expected_sha256!r}",
            )
        if item.rollout_sha256 is not None:
            if seen_sha is None:
                seen_sha = item.rollout_sha256
            elif item.rollout_sha256 != seen_sha:
                raise StudioIntegrityError(
                    "rollout_digest_mismatch",
                    f"{role} step {item.step} rollout_sha256 {item.rollout_sha256!r} conflicts with lane digest {seen_sha!r}",
                )


def compute_achievement_diff(
    baseline_by_seed: Mapping[str, Sequence[str] | None],
    candidate_by_seed: Mapping[str, Sequence[str] | None],
    *,
    rollout_refs: Mapping[int | str, Sequence[str]] | None = None,
) -> AchievementDiffSummary:
    """Compute per-seed and aggregate gained/lost achievements, reusing ``specs._achievement_coverage``."""
    norm_refs = _normalize_rollout_refs(rollout_refs)
    all_seeds = sorted(set(baseline_by_seed) | set(candidate_by_seed))
    if len(all_seeds) > _MAX_SEEDS:
        raise ValueError(f"seed count exceeds limit ({len(all_seeds)} > {_MAX_SEEDS})")
    coverage_input = [
        {
            "world": seed,
            "seed_achievements": None if baseline_by_seed.get(seed) is None else list(baseline_by_seed[seed] or ()),
            "champion_achievements": None if candidate_by_seed.get(seed) is None else list(candidate_by_seed[seed] or ()),
        }
        for seed in all_seeds
    ]
    measured_rows, loss_pairs = _achievement_coverage(coverage_input)
    lost_by_seed = {row["world"]: tuple(lost) for row, lost in loss_pairs}
    measured_set = {row["world"] for row in measured_rows}
    gained_counts: Counter[str] = Counter()
    lost_counts: Counter[str] = Counter()
    seed_diffs: list[AchievementSeedDiff] = []
    divergent: list[str] = []
    for seed in all_seeds:
        ref_pair = norm_refs.get(seed)
        b_ref = None if ref_pair is None else ref_pair[0]
        c_ref = None if ref_pair is None else ref_pair[1]
        if seed not in measured_set:
            if baseline_by_seed.get(seed) is None and candidate_by_seed.get(seed) is None:
                reason = "both_arms_unavailable"
            elif baseline_by_seed.get(seed) is None:
                reason = "baseline_unavailable"
            else:
                reason = "candidate_unavailable"
            seed_diffs.append(
                AchievementSeedDiff(
                    seed=seed,
                    row_id=seed,
                    gained=(),
                    lost=(),
                    available=False,
                    unavailable_reason=reason,
                    baseline_ref=b_ref,
                    candidate_ref=c_ref,
                )
            )
            continue
        base_names = set(baseline_by_seed[seed] or ())
        cand_names = set(candidate_by_seed[seed] or ())
        gained = tuple(sorted(cand_names - base_names))
        lost = lost_by_seed.get(seed, ())
        for name in gained:
            gained_counts[name] += 1
        for name in lost:
            lost_counts[name] += 1
        if gained or lost:
            divergent.append(seed)
        seed_diffs.append(
            AchievementSeedDiff(
                seed=seed,
                row_id=seed,
                gained=gained,
                lost=lost,
                available=True,
                baseline_ref=b_ref,
                candidate_ref=c_ref,
            )
        )
    total_gained = sum(gained_counts.values())
    total_lost = sum(lost_counts.values())
    unavail_count = len(all_seeds) - len(measured_set)
    no_div = len(measured_set) > 0 and unavail_count == 0 and total_gained == 0 and total_lost == 0
    return AchievementDiffSummary(
        rows=tuple(seed_diffs),
        gained_counts=dict(sorted(gained_counts.items())),
        lost_counts=dict(sorted(lost_counts.items())),
        total_gained=total_gained,
        total_lost=total_lost,
        measured_seeds=len(measured_set),
        unavailable_seeds=unavail_count,
        divergent_seeds=tuple(divergent),
        no_divergence=no_div,
    )


def align_episode_steps(
    baseline_steps: Sequence[EpisodeStep | Mapping[str, Any]],
    candidate_steps: Sequence[EpisodeStep | Mapping[str, Any]],
    *,
    run: str,
    seed: str,
    compare_run: str = "",
    baseline_arm: str = "baseline",
    candidate_arm: str = "candidate",
    expected_baseline_sha256: str | None = None,
    expected_candidate_sha256: str | None = None,
    expected_baseline_ref: str | None = None,
    expected_candidate_ref: str | None = None,
) -> tuple[AlignedStepPair, ...]:
    """Align baseline and candidate sequences on step index without coercing missing steps to zero."""
    eff_compare_run = compare_run or run
    base_valid = validate_episode_steps(list(baseline_steps))
    cand_valid = validate_episode_steps(list(candidate_steps))
    _validate_lane_steps(
        base_valid,
        role="baseline",
        expected_run=run,
        expected_seed=seed,
        expected_ref=expected_baseline_ref,
        expected_sha256=expected_baseline_sha256,
    )
    _validate_lane_steps(
        cand_valid,
        role="candidate",
        expected_run=eff_compare_run,
        expected_seed=seed,
        expected_ref=expected_candidate_ref,
        expected_sha256=expected_candidate_sha256,
    )
    if not base_valid and not cand_valid:
        return ()
    base_map = {item.step: item for item in base_valid}
    cand_map = {item.step: item for item in cand_valid}
    all_keys = sorted(set(base_map) | set(cand_map))
    lo, hi = all_keys[0], all_keys[-1]
    indices = range(lo, hi + 1) if (hi - lo + 1) <= MAX_EPISODE_STEPS_PER_LANE else all_keys
    pairs: list[AlignedStepPair] = []
    for step_idx in indices:
        base = base_map.get(step_idx) or EpisodeStep.unavailable(run=run, arm=baseline_arm, seed=seed, step=step_idx)
        cand = cand_map.get(step_idx) or EpisodeStep.unavailable(run=eff_compare_run, arm=candidate_arm, seed=seed, step=step_idx)
        if base.available != cand.available:
            diverged, reason = True, "availability_mismatch"
        elif not base.available:
            diverged, reason = False, None
        elif base.achievements_available and cand.achievements_available and set(base.unlocked) != set(cand.unlocked):
            diverged, reason = True, "unlock_divergence"
        elif base.action != cand.action:
            diverged, reason = True, "action_divergence"
        else:
            diverged, reason = False, None
        pairs.append(AlignedStepPair(step=step_idx, baseline=base, candidate=cand, diverged=diverged, divergence_reason=reason))
    return tuple(pairs)


def _build_mark_node(
    studio: _StudioBundle,
    mark_kind: str,
    values: Sequence[float | None],
    labels: Sequence[str] = (),
) -> tuple[Any, int]:
    """Build a ``synth_glyph.studio.marks`` FrameIR node; omits ``None`` values transparently."""
    if mark_kind not in STUDIO_MARK_KINDS:
        raise ValueError(f"unknown_mark_kind:{mark_kind!r}")
    role_accent = studio.ir.SemanticRole.ACCENT
    role_warn = studio.ir.SemanticRole.WARN
    clean_pairs: list[tuple[str, float]] = []
    unavail = 0
    for idx, val in enumerate(values):
        lbl = _clean_label(labels[idx], f"s{idx}", max_len=24) if idx < len(labels) else f"s{idx}"
        if val is None or isinstance(val, bool) or not math.isfinite(float(val)):
            unavail += 1
            continue
        clean_pairs.append((lbl, float(val)))
    if not clean_pairs:
        node = _lines_node(studio, [(f"mark {mark_kind}: Unavailable", role_warn, False, None)], "mark")
        return node, unavail
    nums = [v for _, v in clean_pairs]
    lo, hi = min(nums), max(nums)
    span_hi = hi if hi > lo else lo + 1.0
    m = studio.marks
    if mark_kind == "spark_line":
        spans = m.spark_line(nums, vmin=lo, vmax=span_hi, role=role_accent)
        return studio.ir.LinesNode(rows=(spans,)), unavail
    if mark_kind == "thin_bar_list":
        rows = tuple((lbl, studio.ir.Measured(v, "", ".2f"), max(abs(span_hi), 1.0), "", role_accent, False) for lbl, v in clean_pairs[:16])
        return m.thin_bar_list(rows), unavail
    if mark_kind == "upset_matrix":
        masks = [1 if v > 0 else 0 for v in nums[:32]]
        return m.upset_matrix(masks, ((0, "pos", role_accent),)), unavail
    if mark_kind == "percentile":
        p50 = m.percentile(nums, 0.5)
        p90 = m.percentile(nums, 0.9)
        return _lines_node(studio, [(f"p50={p50:.2f} p90={p90:.2f}", role_accent, False, None)], "mark"), unavail
    if mark_kind == "kde_curve":
        xs = [lo + (span_hi - lo) * i / 7.0 for i in range(8)]
        ys = m.kde_curve(nums, xs)
        return studio.ir.LinesNode(rows=(m.spark_line(ys, role=role_accent),)), unavail
    if mark_kind == "quantile_whiskers":
        return m.quantile_whiskers((("series", nums, role_accent),), x_min=lo, x_max=span_hi), unavail
    if mark_kind == "occluded_ridge":
        return m.occluded_ridge((("series", nums, role_accent),), x_min=lo, x_max=span_hi), unavail
    if mark_kind == "density_beeswarm":
        return m.density_beeswarm(nums, x_min=lo, x_max=span_hi), unavail
    if mark_kind == "survival_km":
        return m.survival_km((("series", [max(0.0, v) for v in nums], role_accent),), max_x=max(1.0, span_hi)), unavail
    if mark_kind == "radial_chord":
        items = clean_pairs[:4] if len(clean_pairs) >= 2 else [*clean_pairs, ("ref", 0.0)]
        nodes = tuple((lbl, role_accent) for lbl, _ in items)
        dim = len(items)
        mat = [[0.0 if i == j else round(items[j][1] - items[i][1], 4) for j in range(dim)] for i in range(dim)]
        return m.radial_chord(nodes, mat), unavail
    if mark_kind == "alluvial_flow":
        start_bands = tuple(0 for _ in nums)
        end_bands = tuple(0 if v > 0 else 1 for v in nums)
        return m.alluvial_flow((("all", start_bands), ("split", end_bands)), (("pos", role_accent), ("other", role_warn))), unavail
    side = max(2, min(8, math.ceil(math.sqrt(len(nums)))))
    padded = [nums[i % len(nums)] for i in range(side * side)]
    field = [padded[r * side : (r + 1) * side] for r in range(side)]
    return m.isolines(field), unavail


def render_studio_mark(
    mark_kind: str,
    values: Sequence[float | None],
    *,
    labels: Sequence[str] = (),
    title: str = "",
    width: int = 80,
    height: int = 16,
    run: str = "run",
    seed: str = "",
    revision: int = 0,
    studio_loader: StudioLoader | None = None,
) -> StudioViewFrame | StudioUnavailable:
    """Render any of the twelve ``synth_glyph.studio.marks`` primitives with unavailable honesty."""
    if mark_kind not in STUDIO_MARK_KINDS:
        raise ValueError(f"unknown_mark_kind:{mark_kind!r}")
    _check_dims(width, height)
    studio = _resolve_studio(studio_loader)
    if studio is None:
        return StudioUnavailable(kind=f"mark:{mark_kind}", run=run, seed=seed, revision=revision)
    node, unavail = _build_mark_node(studio, mark_kind, values, labels)
    measured = len(values) - unavail
    status = "unavailable" if measured == 0 else "ok"
    cursor = studio.ir.CursorState(run=run, trial=seed, revision=revision, source="studio_views")
    styled = (StyledLine(f"mark={mark_kind} measured={measured} unavailable={unavail}", Style.HEADING if measured else Style.WARNING),)
    return _finalize_scene(
        studio,
        kind=StudioViewKind.ACHIEVEMENT_DIFF,
        title=title or f"Mark {mark_kind}",
        run=run,
        compare_run=run,
        baseline_arm="series",
        candidate_arm=mark_kind,
        seed=seed,
        step=None,
        revision=revision,
        badge=mark_kind,
        status=status,
        row_ids=tuple(labels[:measured]) if labels else (),
        root=studio.ir.SectionNode(title=mark_kind, subtitle=f"n={measured} unavail={unavail}", child=node),
        cursor=cursor,
        styled_lines=styled,
        summary={"mark_kind": mark_kind, "measured_count": measured, "unavailable_count": unavail},
        width=width,
        height=height,
    )


def render_achievement_diff(
    baseline_by_seed: Mapping[str, Sequence[str] | None],
    candidate_by_seed: Mapping[str, Sequence[str] | None],
    *,
    run: str,
    compare_run: str = "",
    baseline_arm: str = "baseline",
    candidate_arm: str = "candidate",
    revision: int = 0,
    selected_seed: str = "",
    title: str = "Achievement diff",
    width: int = 96,
    height: int = 24,
    mark_kind: str | None = None,
    rollout_refs: Mapping[int | str, Sequence[str]] | None = None,
    studio_loader: StudioLoader | None = None,
) -> StudioViewFrame | StudioUnavailable:
    """Render gained and lost achievements across two runs or arms with selectable seed rows."""
    _check_dims(width, height)
    if mark_kind is not None and mark_kind not in SUPPORTED_MARK_KINDS:
        raise ValueError(f"unknown_mark_kind:{mark_kind!r}")
    studio = _resolve_studio(studio_loader)
    if studio is None:
        return StudioUnavailable(kind=StudioViewKind.ACHIEVEMENT_DIFF.value, run=run, seed=selected_seed, revision=revision)
    diff = compute_achievement_diff(baseline_by_seed, candidate_by_seed, rollout_refs=rollout_refs)
    sr = studio.ir.SemanticRole
    if diff.no_divergence:
        status, badge = "no_divergence", "NO DIVERGENCE"
    elif diff.divergent_seeds:
        status, badge = "diverged", f"+{diff.total_gained} / -{diff.total_lost}"
    elif diff.measured_seeds == 0:
        status, badge = "unavailable", "UNAVAILABLE"
    else:
        status, badge = "incomplete", f"UNAVAIL {diff.unavailable_seeds}"

    kpis = studio.ir.KPIStripNode(
        items=(
            studio.ir.KPIItem("Gained", studio.ir.Measured(float(diff.total_gained), "", ".0f"), role=sr.GOOD),
            studio.ir.KPIItem("Lost", studio.ir.Measured(float(diff.total_lost), "", ".0f"), role=sr.WARN if diff.total_lost else sr.INK),
            studio.ir.KPIItem("Diverged", studio.ir.Measured(float(len(diff.divergent_seeds)), "", ".0f"), role=sr.ACCENT),
            studio.ir.KPIItem("Unavail", studio.ir.Measured(float(diff.unavailable_seeds), "", ".0f"), role=sr.MUTED),
        ),
        size=studio.ir.Size.fixed(3),
    )
    ir_rows: list[tuple[str, Any, bool, str | None]] = []
    styled: list[StyledLine] = [
        StyledLine(f"{title} | run={run} | {baseline_arm} vs {candidate_arm} | +{diff.total_gained} -{diff.total_lost} | rev={revision}", Style.HEADING)
    ]
    if diff.no_divergence:
        banner = f"No divergence across {diff.measured_seeds} measured seeds"
        ir_rows.append((banner, sr.GOOD, True, None))
        styled.append(StyledLine(banner, Style.ADDED))
    for item in diff.rows:
        prefix = "▸ " if item.row_id == selected_seed else "  "
        ref_suffix = (
            f" | {item.baseline_ref} vs {item.candidate_ref}"
            if item.baseline_ref is not None and item.candidate_ref is not None
            else ""
        )
        if not item.available:
            line = f"{prefix}{item.seed} | Unavailable ({item.unavailable_reason}){ref_suffix}"
            ir_rows.append((line, sr.WARN, item.row_id == selected_seed, item.row_id))
            styled.append(StyledLine(line, Style.WARNING, key=item.row_id))
            continue
        g_txt = ",".join(item.gained) if item.gained else "none"
        l_txt = ",".join(item.lost) if item.lost else "none"
        state_txt = "no divergence" if not item.gained and not item.lost else f"+{len(item.gained)} [{g_txt}] -{len(item.lost)} [{l_txt}]"
        line = f"{prefix}{item.seed} | {state_txt}{ref_suffix}"
        role = sr.WARN if item.lost else (sr.GOOD if item.gained else sr.MUTED)
        st = Style.ADDED if item.row_id == selected_seed or (item.gained and not item.lost) else (Style.WARNING if item.lost else Style.NORMAL)
        ir_rows.append((line, role, item.row_id == selected_seed, item.row_id))
        styled.append(StyledLine(line, st, key=item.row_id))

    children = [kpis, studio.ir.SectionNode(title="Seeds", subtitle=f"{diff.measured_seeds}/{len(diff.rows)} measured", child=_lines_node(studio, ir_rows, "seed"))]
    if mark_kind in STUDIO_MARK_KINDS:
        vals = [None if not r.available else float(len(r.gained) - len(r.lost)) for r in diff.rows]
        mnode, _ = _build_mark_node(studio, mark_kind, vals, [r.seed for r in diff.rows])
        children.append(studio.ir.SectionNode(title=f"Mark · {mark_kind}", subtitle="", child=mnode, size=studio.ir.Size.fixed(5)))
    elif mark_kind is not None:
        children.append(_lines_node(studio, [(f"mark={mark_kind}", sr.MUTED, False, None)], "mark"))

    cursor = studio.ir.CursorState(
        run=run,
        compare=compare_run or run,
        trial=selected_seed,
        revision=revision,
        compare_arms=(baseline_arm, candidate_arm),
        source="studio_views",
    )
    summary = {
        "status": status,
        "no_divergence": diff.no_divergence,
        "total_gained": diff.total_gained,
        "total_lost": diff.total_lost,
        "gained_counts": dict(diff.gained_counts),
        "lost_counts": dict(diff.lost_counts),
        "measured_seeds": diff.measured_seeds,
        "unavailable_seeds": diff.unavailable_seeds,
        "divergent_seeds": list(diff.divergent_seeds),
        "mark_kind": mark_kind,
        "rows": [
            {
                "seed": r.seed,
                "row_id": r.row_id,
                "gained": list(r.gained),
                "lost": list(r.lost),
                "available": r.available,
                "unavailable_reason": r.unavailable_reason,
                **(
                    {"baseline_ref": r.baseline_ref, "candidate_ref": r.candidate_ref}
                    if r.baseline_ref is not None and r.candidate_ref is not None
                    else {}
                ),
            }
            for r in diff.rows
        ],
    }
    return _finalize_scene(
        studio,
        kind=StudioViewKind.ACHIEVEMENT_DIFF,
        title=title,
        run=run,
        compare_run=compare_run or run,
        baseline_arm=baseline_arm,
        candidate_arm=candidate_arm,
        seed=selected_seed,
        step=None,
        revision=revision,
        badge=badge,
        status=status,
        row_ids=tuple(r.row_id for r in diff.rows),
        root=studio.ir.ColNode(children=tuple(children)),
        cursor=cursor,
        styled_lines=tuple(styled),
        summary=summary,
        width=width,
        height=height,
    )


def _format_rollout_tag(rollout_ref: str | None, rollout_sha256: str | None) -> str:
    parts: list[str] = []
    if rollout_ref:
        parts.append(rollout_ref)
    if rollout_sha256:
        parts.append(f"sha={rollout_sha256[:8]}")
    return " ".join(parts)


def _lane_rollout_identity(steps: Sequence[EpisodeStep]) -> tuple[str | None, str | None]:
    ref = next((st.rollout_ref for st in steps if st.rollout_ref is not None), None)
    sha = next((st.rollout_sha256 for st in steps if st.rollout_sha256 is not None), None)
    return ref, sha


def _format_step_cell(step: EpisodeStep, *, active: bool) -> str:
    marker = "▸" if active else " "
    tag = _format_rollout_tag(step.rollout_ref, step.rollout_sha256)
    suffix = f" [{tag}]" if tag else ""
    if not step.available:
        return f"{marker}t={step.step:>3} unavailable ({step.effective_unavailable_reason}){suffix}"
    act = step.action if step.action is not None else "unavailable"
    if not step.achievements_available:
        ach = "ach:unavailable"
    elif step.unlocked:
        ach = "+" + ",".join(step.unlocked)
    else:
        ach = "-"
    pos = f" ({step.position[0]},{step.position[1]})" if step.position is not None else ""
    return f"{marker}t={step.step:>3} {act}{pos} | {ach}{suffix}"


def _build_overlay_grid(
    studio: _StudioBundle,
    pairs: Sequence[AlignedStepPair],
    *,
    baseline_arm: str,
    candidate_arm: str,
    first_div: int | None,
    map_rows: Sequence[str] | None,
) -> Any | None:
    base_pts = [p.baseline.position for p in pairs if p.baseline.available and p.baseline.position is not None]
    cand_pts = [p.candidate.position for p in pairs if p.candidate.available and p.candidate.position is not None]
    all_pts = [*base_pts, *cand_pts]
    if not all_pts and not map_rows:
        return None
    if map_rows:
        rows = tuple(str(r) for r in map_rows)
        h, w = len(rows), len(rows[0]) if rows else 0
    else:
        w = max(x for x, _ in all_pts) + 1
        h = max(y for _, y in all_pts) + 1
        if w > _MAX_GRID_DIM or h > _MAX_GRID_DIM:
            return None
        rows = tuple("." * w for _ in range(h))
    in_bounds = lambda pt: 0 <= pt[0] < w and 0 <= pt[1] < h
    base_in = tuple(pt for pt in base_pts if in_bounds(pt))
    cand_in = tuple(pt for pt in cand_pts if in_bounds(pt))
    fork_pos = None
    if first_div is not None:
        match = next((p for p in pairs if p.step == first_div), None)
        if match is not None:
            cand_p = match.baseline.position or match.candidate.position
            if cand_p is not None and in_bounds(cand_p):
                fork_pos = cand_p
    overlays = ()
    if cand_in:
        overlays = (
            studio.ir.GhostOverlay(
                label=candidate_arm,
                path=cand_in,
                fork_step=first_div,
                fork_pos=fork_pos,
                role=studio.ir.SemanticRole.WARN,
            ),
        )
    pins = tuple((x, y, "B", studio.ir.SemanticRole.GOOD, i == len(base_in) - 1) for i, (x, y) in enumerate(base_in[-1:]))
    return studio.ir.TileGridNode(
        rows=rows,
        pins=pins,
        ghost_overlays=overlays,
        cell_width=1,
        caption=f"{baseline_arm} / {candidate_arm}",
        size=studio.ir.Size.fixed(min(h + 1, 8)),
    )


def _scrubber_records(studio: _StudioBundle, pairs: Sequence[AlignedStepPair], first_div: int | None) -> list[Any]:
    records = []
    for pair in pairs:
        if not pair.baseline.available and not pair.candidate.available:
            continue
        if not pair.baseline.available or not pair.candidate.available:
            val: Any = studio.ir.Unavailable("step_not_recorded", "missing")
        else:
            val = studio.ir.Measured(1.0 if pair.diverged else 0.0, "div", ".0f")
        milestone = (pair.baseline.unlocked or pair.candidate.unlocked or (None,))[0]
        disagreement = studio.ir.Measured(1.0, "div", ".0f") if pair.diverged else None
        records.append(
            studio.scrubber.StepRecord(
                step=pair.step,
                value=val,
                milestone=milestone,
                disagreement=disagreement,
                fork=(first_div is not None and pair.step == first_div),
            )
        )
    return records


def _render_pairs_frame(
    studio: _StudioBundle,
    pairs: Sequence[AlignedStepPair],
    *,
    kind: StudioViewKind,
    run: str,
    compare_run: str,
    baseline_arm: str,
    candidate_arm: str,
    seed: str,
    cursor_step: int | None,
    revision: int,
    link_group: str,
    window: int,
    map_rows: Sequence[str] | None,
    title: str,
    width: int,
    height: int,
    scrubber_obj: Any | None = None,
) -> StudioViewFrame:
    sr = studio.ir.SemanticRole
    group = link_group or f"seed:{seed}"
    if not pairs:
        cursor = studio.ir.CursorState(run=run, compare=compare_run, trial=seed, step=0, link_group=group, revision=revision, compare_arms=(baseline_arm, candidate_arm), source="studio_views")
        unav_line = f"{seed} | unavailable (no_recorded_steps)"
        return _finalize_scene(
            studio,
            kind=kind,
            title=title,
            run=run,
            compare_run=compare_run,
            baseline_arm=baseline_arm,
            candidate_arm=candidate_arm,
            seed=seed,
            step=None,
            revision=revision,
            badge="UNAVAILABLE",
            status="unavailable",
            row_ids=(),
            root=_lines_node(studio, [(unav_line, sr.WARN, True, None)], "step"),
            cursor=cursor,
            styled_lines=(StyledLine(unav_line, Style.WARNING),),
            summary={"status": "unavailable", "no_divergence": False, "first_divergence_step": None, "divergent_steps": [], "step_count": 0},
            width=width,
            height=height,
        )
    div_steps = tuple(p.step for p in pairs if p.diverged)
    first_div = div_steps[0] if div_steps else None
    step_list = [p.step for p in pairs]
    active_step = step_list[0] if cursor_step is None else max(step_list[0], min(step_list[-1], cursor_step))
    active_idx = next((i for i, p in enumerate(pairs) if p.step >= active_step), len(pairs) - 1)
    win = max(1, min(64, window))
    start = max(0, min(active_idx - win // 2, len(pairs) - win))
    visible = pairs[start : start + win]

    base_rows = []
    cand_rows = []
    row_ids: list[str] = []
    styled: list[StyledLine] = [
        StyledLine(
            f"{title} | run={run} | seed={seed} | step={active_step} | rev={revision} | {baseline_arm} vs {candidate_arm}",
            Style.HEADING,
        )
    ]
    base_ref, base_sha = _lane_rollout_identity([p.baseline for p in pairs])
    cand_ref, cand_sha = _lane_rollout_identity([p.candidate for p in pairs])
    base_tag = _format_rollout_tag(base_ref, base_sha)
    cand_tag = _format_rollout_tag(cand_ref, cand_sha)
    if base_tag or cand_tag:
        styled.append(
            StyledLine(
                f"refs | {baseline_arm}: {base_tag or 'unavailable'} || {candidate_arm}: {cand_tag or 'unavailable'}",
                Style.NORMAL,
            )
        )
    if first_div is None:
        any_recorded = any(p.baseline.available and p.candidate.available for p in pairs)
        status = "no_divergence" if any_recorded else "unavailable"
        badge = "NO DIVERGENCE" if any_recorded else "UNAVAILABLE"
        if any_recorded:
            styled.append(StyledLine(f"No divergence on {seed}", Style.ADDED))
    else:
        status, badge = "diverged", f"FORK t={first_div}"

    for pair in visible:
        rid = f"{seed}:step:{pair.step}"
        row_ids.append(rid)
        is_active = pair.step == active_step
        b_txt = _format_step_cell(pair.baseline, active=is_active)
        c_txt = _format_step_cell(pair.candidate, active=is_active)
        b_role = sr.WARN if not pair.baseline.available else (sr.ACCENT if is_active else (sr.GOOD if pair.diverged else sr.INK))
        c_role = sr.WARN if not pair.candidate.available else (sr.CRIT if pair.diverged else (sr.ACCENT if is_active else sr.INK))
        base_rows.append((b_txt, b_role, is_active, rid))
        cand_rows.append((c_txt, c_role, is_active, rid))
        tag = f" [{pair.divergence_reason}]" if pair.diverged and pair.divergence_reason else ""
        st = Style.WARNING if (pair.diverged or not pair.baseline.available or not pair.candidate.available) else (Style.ADDED if is_active else Style.NORMAL)
        styled.append(StyledLine(f"{baseline_arm}: {b_txt.strip()} || {candidate_arm}: {c_txt.strip()}{tag}", st, key=rid))

    base_sub = _clean_label(f"{run}:{seed}" + (f" · {base_tag}" if base_tag else ""), f"{run}:{seed}", max_len=160)
    cand_sub = _clean_label(f"{compare_run}:{seed}" + (f" · {cand_tag}" if cand_tag else ""), f"{compare_run}:{seed}", max_len=160)
    split = studio.ir.SplitNode(
        direction="h",
        ratio=0.5,
        stack_below=64,
        first=studio.ir.SectionNode(title=baseline_arm, subtitle=base_sub, child=_lines_node(studio, base_rows, "baseline")),
        second=studio.ir.SectionNode(title=candidate_arm, subtitle=cand_sub, child=_lines_node(studio, cand_rows, "candidate")),
    )
    active_scrubber = scrubber_obj
    if active_scrubber is None:
        active_scrubber = studio.scrubber.TimeScrubber(
            min_step=step_list[0],
            max_step=step_list[-1],
            step=active_step,
            records=_scrubber_records(studio, pairs, first_div),
        )
    strip_vals = tuple(
        studio.ir.Unavailable("step_not_recorded", "missing")
        if (not p.baseline.available or not p.candidate.available)
        else studio.ir.Measured(1.0 if p.diverged else 0.0, "div", ".0f")
        for p in pairs
    )
    children: list[Any] = [
        active_scrubber.build_node(width=max(24, width - 4), label=seed, size=studio.ir.Size.fixed(1)),
        studio.ir.DisagreementStripNode(
            values=strip_vals,
            cursor_step=active_step,
            peak_steps=div_steps,
            label="divergence",
            unit="div",
            size=studio.ir.Size.fixed(3),
        ),
        split,
    ]
    overlay = _build_overlay_grid(studio, pairs, baseline_arm=baseline_arm, candidate_arm=candidate_arm, first_div=first_div, map_rows=map_rows)
    if overlay is not None:
        children.append(overlay)
    cursor = studio.ir.CursorState(
        run=run,
        compare=compare_run,
        trial=seed,
        step=active_step,
        link_group=group,
        revision=revision,
        compare_arms=(baseline_arm, candidate_arm),
        ghost="on" if overlay is not None else "off",
        source="studio_views",
    )
    summary = {
        "status": status,
        "no_divergence": status == "no_divergence",
        "run": run,
        "compare_run": compare_run,
        "baseline_arm": baseline_arm,
        "candidate_arm": candidate_arm,
        "seed": seed,
        "step": active_step,
        "revision": revision,
        "link_group": group,
        "first_divergence_step": first_div,
        "divergent_steps": list(div_steps),
        "has_overlay": overlay is not None,
        "step_count": len(pairs),
        **({} if base_ref is None else {"baseline_rollout_ref": base_ref}),
        **({} if base_sha is None else {"baseline_rollout_sha256": base_sha}),
        **({} if cand_ref is None else {"candidate_rollout_ref": cand_ref}),
        **({} if cand_sha is None else {"candidate_rollout_sha256": cand_sha}),
    }
    return _finalize_scene(
        studio,
        kind=kind,
        title=title,
        run=run,
        compare_run=compare_run,
        baseline_arm=baseline_arm,
        candidate_arm=candidate_arm,
        seed=seed,
        step=active_step,
        revision=revision,
        badge=badge,
        status=status,
        row_ids=tuple(row_ids),
        root=studio.ir.ColNode(children=tuple(children)),
        cursor=cursor,
        styled_lines=tuple(styled),
        summary=summary,
        width=width,
        height=height,
    )


def render_aligned_rollouts(
    baseline_steps: Sequence[EpisodeStep | Mapping[str, Any]],
    candidate_steps: Sequence[EpisodeStep | Mapping[str, Any]],
    *,
    run: str,
    seed: str,
    compare_run: str = "",
    baseline_arm: str = "baseline",
    candidate_arm: str = "candidate",
    cursor_step: int | None = None,
    revision: int = 0,
    link_group: str = "",
    window: int = 12,
    map_rows: Sequence[str] | None = None,
    title: str = "Aligned rollouts",
    width: int = 100,
    height: int = 24,
    expected_baseline_sha256: str | None = None,
    expected_candidate_sha256: str | None = None,
    expected_baseline_ref: str | None = None,
    expected_candidate_ref: str | None = None,
    studio_loader: StudioLoader | None = None,
) -> StudioViewFrame | StudioUnavailable:
    """Render side-by-side aligned baseline and candidate steps for one seed with explicit gaps."""
    _check_dims(width, height)
    studio = _resolve_studio(studio_loader)
    if studio is None:
        return StudioUnavailable(kind=StudioViewKind.ALIGNED_ROLLOUTS.value, run=run, seed=seed, revision=revision)
    pairs = align_episode_steps(
        baseline_steps,
        candidate_steps,
        run=run,
        seed=seed,
        compare_run=compare_run,
        baseline_arm=baseline_arm,
        candidate_arm=candidate_arm,
        expected_baseline_sha256=expected_baseline_sha256,
        expected_candidate_sha256=expected_candidate_sha256,
        expected_baseline_ref=expected_baseline_ref,
        expected_candidate_ref=expected_candidate_ref,
    )
    return _render_pairs_frame(
        studio,
        pairs,
        kind=StudioViewKind.ALIGNED_ROLLOUTS,
        run=run,
        compare_run=compare_run or run,
        baseline_arm=baseline_arm,
        candidate_arm=candidate_arm,
        seed=seed,
        cursor_step=cursor_step,
        revision=revision,
        link_group=link_group,
        window=window,
        map_rows=map_rows,
        title=title,
        width=width,
        height=height,
    )


class StudioStepController:
    """Shared step scrubber synchronizing linked panes via ``TimeScrubber`` and ``LinkBus``."""

    def __init__(
        self,
        studio: _StudioBundle,
        pairs: tuple[AlignedStepPair, ...],
        *,
        run: str,
        compare_run: str,
        baseline_arm: str,
        candidate_arm: str,
        seed: str,
        link_group: str,
        initial_step: int,
        initial_revision: int,
        pane_ids: tuple[str, ...],
    ) -> None:
        self._studio = studio
        self._pairs = pairs
        self._by_step = {p.step: p for p in pairs}
        self.run = run
        self.compare_run = compare_run
        self.baseline_arm = baseline_arm
        self.candidate_arm = candidate_arm
        self.seed = seed
        self.link_group = link_group
        self.pane_ids = pane_ids
        self._origin = pane_ids[0]
        self.first_divergence_step = next((p.step for p in pairs if p.diverged), None)
        lo = pairs[0].step if pairs else 0
        hi = pairs[-1].step if pairs else 0
        self._scrubber = studio.scrubber.TimeScrubber(
            min_step=lo,
            max_step=hi,
            step=initial_step,
            records=_scrubber_records(studio, pairs, self.first_divergence_step),
        )
        self._bus = studio.link.LinkBus()
        base_cursor = studio.ir.CursorState(
            run=run,
            compare=compare_run,
            trial=seed,
            step=self._scrubber.step,
            link_group=link_group,
            revision=initial_revision,
            compare_arms=(baseline_arm, candidate_arm),
            source="init",
        )
        for pid in pane_ids:
            self._bus.register(pid, base_cursor, link_group=link_group)
        self._history: list[StepHopReceipt] = [self._receipt("init", ok=True, reason="ok")]

    @classmethod
    def create(
        cls,
        baseline_steps: Sequence[EpisodeStep | Mapping[str, Any]],
        candidate_steps: Sequence[EpisodeStep | Mapping[str, Any]],
        *,
        run: str,
        seed: str,
        compare_run: str = "",
        baseline_arm: str = "baseline",
        candidate_arm: str = "candidate",
        link_group: str = "",
        initial_step: int | None = None,
        initial_revision: int = 0,
        pane_ids: Sequence[str] = ("baseline", "candidate", "scrubber"),
        expected_baseline_sha256: str | None = None,
        expected_candidate_sha256: str | None = None,
        expected_baseline_ref: str | None = None,
        expected_candidate_ref: str | None = None,
        studio_loader: StudioLoader | None = None,
    ) -> StudioStepController | StudioUnavailable:
        if not pane_ids:
            raise ValueError("pane_ids must be non-empty")
        studio = _resolve_studio(studio_loader)
        if studio is None:
            return StudioUnavailable(kind=StudioViewKind.STEP_SCRUBBER.value, run=run, seed=seed, revision=initial_revision)
        pairs = align_episode_steps(
            baseline_steps,
            candidate_steps,
            run=run,
            seed=seed,
            compare_run=compare_run,
            baseline_arm=baseline_arm,
            candidate_arm=candidate_arm,
            expected_baseline_sha256=expected_baseline_sha256,
            expected_candidate_sha256=expected_candidate_sha256,
            expected_baseline_ref=expected_baseline_ref,
            expected_candidate_ref=expected_candidate_ref,
        )
        lo = pairs[0].step if pairs else 0
        hi = pairs[-1].step if pairs else 0
        start = lo if initial_step is None else max(lo, min(hi, initial_step))
        return cls(
            studio,
            pairs,
            run=run,
            compare_run=compare_run or run,
            baseline_arm=baseline_arm,
            candidate_arm=candidate_arm,
            seed=seed,
            link_group=link_group or f"seed:{seed}",
            initial_step=start,
            initial_revision=initial_revision,
            pane_ids=tuple(pane_ids),
        )

    @property
    def step(self) -> int:
        return int(self._scrubber.step)

    @property
    def revision(self) -> int:
        return int(self._bus.get_cursor(self._origin).revision)

    def pane_cursor(self, pane_id: str) -> Any:
        return self._bus.get_cursor(pane_id)

    def scrubber_quantity(self, step: int | None = None) -> Any:
        return self._scrubber.query_step(step)

    def query_step(self, step: int | None = None) -> tuple[EpisodeStep, EpisodeStep]:
        idx = self.step if step is None else step
        pair = self._by_step.get(idx)
        if pair is None:
            return (
                EpisodeStep.unavailable(run=self.run, arm=self.baseline_arm, seed=self.seed, step=idx),
                EpisodeStep.unavailable(run=self.compare_run, arm=self.candidate_arm, seed=self.seed, step=idx),
            )
        return pair.baseline, pair.candidate

    def history(self) -> tuple[StepHopReceipt, ...]:
        return tuple(self._history)

    def _receipt(self, action: str, *, ok: bool, reason: str) -> StepHopReceipt:
        base, cand = self.query_step(self.step)
        pair = self._by_step.get(self.step)
        pane_revs = {pid: int(self._bus.get_cursor(pid).revision) for pid in self.pane_ids}
        rec = StepHopReceipt(
            ok=ok,
            action=action,
            run=self.run,
            compare_run=self.compare_run,
            seed=self.seed,
            step=self.step,
            revision=pane_revs[self._origin],
            diverged=False if pair is None else pair.diverged,
            baseline=base,
            candidate=cand,
            pane_revisions=pane_revs,
            link_group=self.link_group,
            reason=reason,
        )
        return rec

    def _record_and_publish(self, action: str, *, source: str = "human") -> StepHopReceipt:
        rec_at = self._scrubber.record_at()
        patch: dict[str, Any] = {
            "run": self.run,
            "compare": self.compare_run,
            "trial": self.seed,
            "step": self.step,
            "playback_state": self._scrubber.playback.value,
            "playing": self._scrubber.playback != self._studio.scrubber.PlaybackMode.PAUSED,
        }
        if rec_at is not None and rec_at.milestone:
            patch["milestone"] = rec_at.milestone
        link_receipt = self._bus.publish(self._origin, source=source, **patch)
        base, cand = self.query_step(self.step)
        reason = link_receipt.reason if not link_receipt.ok else ("step_not_recorded" if (not base.available or not cand.available) else "ok")
        hop = self._receipt(action, ok=bool(link_receipt.ok), reason=reason)
        self._history.append(hop)
        if len(self._history) > _MAX_HOP_HISTORY:
            self._history = self._history[-_MAX_HOP_HISTORY:]
        return hop

    def next(self, *, source: str = "human") -> StepHopReceipt:
        self._scrubber.step_by(1)
        return self._record_and_publish("next", source=source)

    def prev(self, *, source: str = "human") -> StepHopReceipt:
        self._scrubber.step_by(-1)
        return self._record_and_publish("prev", source=source)

    def seek(self, step: int, *, source: str = "human") -> StepHopReceipt:
        self._scrubber.jump_to(step)
        return self._record_and_publish("seek", source=source)

    def jump_to_first_divergence(self, *, source: str = "human") -> StepHopReceipt:
        target = self._scrubber.jump_fork()
        if target is None:
            hop = self._receipt("jump_to_first_divergence", ok=False, reason="no_divergence")
            self._history.append(hop)
            return hop
        return self._record_and_publish("jump_to_first_divergence", source=source)

    def jump_divergence(self, direction: Literal[-1, 1], *, source: str = "human") -> StepHopReceipt:
        action = "jump_next_divergence" if direction > 0 else "jump_prev_divergence"
        if self._scrubber.jump_disagreement(direction) is None:
            hop = self._receipt(action, ok=False, reason="no_divergence")
            self._history.append(hop)
            return hop
        return self._record_and_publish(action, source=source)

    def jump_milestone(self, direction: Literal[-1, 1], *, source: str = "human") -> StepHopReceipt:
        action = "jump_next_milestone" if direction > 0 else "jump_prev_milestone"
        if self._scrubber.jump_milestone(direction) is None:
            hop = self._receipt(action, ok=False, reason="no_milestone")
            self._history.append(hop)
            return hop
        return self._record_and_publish(action, source=source)

    def render(self, *, width: int = 100, height: int = 24, window: int = 12, map_rows: Sequence[str] | None = None, title: str = "Step scrubber") -> StudioViewFrame:
        _check_dims(width, height)
        return _render_pairs_frame(
            self._studio,
            self._pairs,
            kind=StudioViewKind.STEP_SCRUBBER,
            run=self.run,
            compare_run=self.compare_run,
            baseline_arm=self.baseline_arm,
            candidate_arm=self.candidate_arm,
            seed=self.seed,
            cursor_step=self.step,
            revision=self.revision,
            link_group=self.link_group,
            window=window,
            map_rows=map_rows,
            title=title,
            width=width,
            height=height,
            scrubber_obj=self._scrubber,
        )


def render_filmstrip_wall(
    tiles: Sequence[Mapping[str, Any]],
    *,
    run: str,
    compare_run: str = "",
    baseline_arm: str = "baseline",
    candidate_arm: str = "candidate",
    columns: int = 5,
    selected_seed: str = "",
    filter_expr: str = "all",
    step: int = 0,
    revision: int = 0,
    title: str = "World wall 5x2",
    width: int = 100,
    height: int = 24,
    studio_loader: StudioLoader | None = None,
) -> StudioViewFrame | StudioUnavailable:
    """Mount a synchronized 5x2 ``FilmstripWallNode`` over per-seed world tiles."""
    _check_dims(width, height)
    if len(tiles) > _MAX_SEEDS:
        raise ValueError(f"filmstrip tile count exceeds limit ({len(tiles)} > {_MAX_SEEDS})")
    studio = _resolve_studio(studio_loader)
    if studio is None:
        return StudioUnavailable(kind=StudioViewKind.FILMSTRIP.value, run=run, seed=selected_seed, revision=revision)
    built = []
    for raw in tiles:
        tid = _clean_label(str(raw["seed"]), "seed", max_len=95)
        rows = tuple(str(r) for r in (raw.get("rows") or ("...", "...", "...")))
        grid = studio.ir.TileGridNode(rows=rows, cell_width=1)
        missing = tuple(_clean_label(str(m), "", max_len=64) for m in (raw.get("missing_milestones") or ()) if m)
        tags = tuple(_clean_label(str(t), "", max_len=32) for t in (raw.get("tags") or ()) if t)
        badge = _clean_label(str(raw.get("badge") or (f"-{len(missing)}" if missing else "ok")), "ok", max_len=24)
        metric_raw = raw.get("metric")
        metric = studio.ir.Unavailable("missing", "missing") if metric_raw is None else studio.ir.Measured(float(metric_raw), "", ".1f")
        t_step = int(raw.get("step", step)) if type(raw.get("step", step)) is int and int(raw.get("step", step)) >= 0 else step
        built.append(studio.ir.FilmstripTile(tile_id=tid, label=tid, badge=badge, body=grid, tags=tags, missing_milestones=missing, metric=metric, step=t_step))
    cols, grid_rows = studio.filmstrip.compute_wall_grid(len(built), width, preferred_columns=columns)
    visible = studio.filmstrip.filter_filmstrip_tiles(built, filter_expr)
    wall = studio.filmstrip.build_filmstrip_wall(built, columns=max(1, cols), selected_id=selected_seed, filter_expr=filter_expr)
    row_ids = tuple(t.tile_id for t in visible)
    styled = [StyledLine(f"{title} | {cols}x{grid_rows} | visible={len(visible)}/{len(built)} | filter={filter_expr}", Style.HEADING)]
    for t in visible:
        miss_txt = f" missing={','.join(t.missing_milestones)}" if t.missing_milestones else ""
        styled.append(StyledLine(f"  {t.tile_id} [{t.badge}] step={t.step}{miss_txt}", Style.WARNING if t.missing_milestones else Style.NORMAL, key=t.tile_id))
    cursor = studio.ir.CursorState(run=run, compare=compare_run or run, trial=selected_seed, filter_expr=filter_expr, step=step, revision=revision, compare_arms=(baseline_arm, candidate_arm), viewport_mode="wall_5x2", source="studio_views")
    return _finalize_scene(
        studio,
        kind=StudioViewKind.FILMSTRIP,
        title=title,
        run=run,
        compare_run=compare_run or run,
        baseline_arm=baseline_arm,
        candidate_arm=candidate_arm,
        seed=selected_seed,
        step=step,
        revision=revision,
        badge=f"{len(visible)}/{len(built)}",
        status="ok" if visible else "unavailable",
        row_ids=row_ids,
        root=wall,
        cursor=cursor,
        styled_lines=tuple(styled),
        summary={"columns": cols, "rows": grid_rows, "visible_tiles": list(row_ids), "total_tiles": len(built), "filter_expr": filter_expr},
        width=width,
        height=height,
    )


def render_achievement_heatmap(
    achievements: Sequence[str],
    seeds: Sequence[str],
    matrix: Sequence[Sequence[float | None]],
    *,
    run: str,
    compare_run: str = "",
    baseline_arm: str = "baseline",
    candidate_arm: str = "candidate",
    selected_achievement: str = "",
    selected_seed: str = "",
    revision: int = 0,
    title: str = "Achievement heatmap",
    width: int = 96,
    height: int = 24,
    studio_loader: StudioLoader | None = None,
) -> StudioViewFrame | StudioUnavailable:
    """Mount an achievement-by-seed ``HeatmapMatrixNode`` keeping ``None`` as ``Unavailable``."""
    _check_dims(width, height)
    if not achievements or not seeds:
        raise ValueError("heatmap requires non-empty achievements and seeds")
    if len(achievements) > _MAX_SEEDS or len(seeds) > _MAX_SEEDS:
        raise ValueError(f"heatmap dimensions exceed limit ({_MAX_SEEDS})")
    studio = _resolve_studio(studio_loader)
    if studio is None:
        return StudioUnavailable(kind=StudioViewKind.HEATMAP.value, run=run, seed=selected_seed, revision=revision)
    cells = []
    unavail = 0
    for row in matrix:
        if len(row) != len(seeds):
            raise ValueError("heatmap matrix column count mismatch")
        c_row = []
        for val in row:
            if val is None:
                unavail += 1
                c_row.append(studio.ir.Unavailable("step_not_recorded", "missing"))
            else:
                c_row.append(studio.ir.Measured(float(val), "", ".0f"))
        cells.append(tuple(c_row))
    node = studio.ir.HeatmapMatrixNode(
        row_labels=tuple(achievements),
        col_labels=tuple(seeds),
        cells=tuple(cells),
        selected_row=selected_achievement,
        selected_col=selected_seed,
    )
    styled = [StyledLine(f"{title} | {len(achievements)}x{len(seeds)} | unavailable={unavail}", Style.HEADING)]
    for ach, row in zip(achievements, matrix, strict=True):
        vals_txt = " ".join("Unavailable" if v is None else f"{int(v) if float(v).is_integer() else v}" for v in row)
        styled.append(StyledLine(f"  {ach}: {vals_txt}", Style.NORMAL, key=ach))
    cursor = studio.ir.CursorState(run=run, compare=compare_run or run, trial=selected_seed, milestone=selected_achievement, revision=revision, compare_arms=(baseline_arm, candidate_arm), source="studio_views")
    return _finalize_scene(
        studio,
        kind=StudioViewKind.HEATMAP,
        title=title,
        run=run,
        compare_run=compare_run or run,
        baseline_arm=baseline_arm,
        candidate_arm=candidate_arm,
        seed=selected_seed,
        step=None,
        revision=revision,
        badge=f"{len(achievements)}x{len(seeds)}",
        status="ok",
        row_ids=tuple(seeds),
        root=node,
        cursor=cursor,
        styled_lines=tuple(styled),
        summary={"achievements": list(achievements), "seeds": list(seeds), "unavailable_cells": unavail},
        width=width,
        height=height,
    )


def render_storyboard_view(
    storyboard_id: str,
    title: str,
    beats: Sequence[Mapping[str, Any]],
    *,
    run: str,
    seed: str = "",
    revision: int = 0,
    width: int = 96,
    height: int = 24,
    studio_loader: StudioLoader | None = None,
) -> StudioViewFrame | StudioUnavailable:
    """Validate and serialize a read-only ``synth_glyph.studio.filmstrip.Storyboard``."""
    _check_dims(width, height)
    if not (1 <= len(beats) <= _MAX_BEATS):
        raise ValueError(f"storyboard requires 1..{_MAX_BEATS} beats")
    studio = _resolve_studio(studio_loader)
    if studio is None:
        return StudioUnavailable(kind=StudioViewKind.STORYBOARD.value, run=run, seed=seed, revision=revision)
    sb_beats = tuple(
        studio.filmstrip.StoryboardBeat(
            step=b.get("step"),
            trial=b.get("trial"),
            milestone=b.get("milestone"),
            ghost=b.get("ghost"),
            saliency=b.get("saliency"),
            viewport_mode=b.get("viewport_mode"),
            filter_expr=b.get("filter_expr"),
            label=str(b.get("label", "")),
            hold_ms=int(b.get("hold_ms", 500)),
        )
        for b in beats
    )
    sb = studio.filmstrip.Storyboard(storyboard_id=storyboard_id, title=title, beats=sb_beats)
    sb_json = studio.filmstrip.storyboard_to_json(sb)
    ir_rows = []
    styled = [StyledLine(f"{title} | storyboard={storyboard_id} | beats={len(sb_beats)} | rev={revision}", Style.HEADING)]
    row_ids: list[str] = []
    for idx, beat in enumerate(sb_beats):
        rid = f"beat-{idx}"
        row_ids.append(rid)
        step_txt = "Unavailable" if beat.step is None else str(beat.step)
        line = f"  {idx + 1}. step={step_txt} trial={beat.trial or '-'} {beat.label}".rstrip()
        ir_rows.append((line, studio.ir.SemanticRole.INK, idx == 0, rid))
        styled.append(StyledLine(line, Style.NORMAL, key=rid))
    cursor = studio.ir.CursorState(run=run, trial=seed or (sb_beats[0].trial or ""), step=sb_beats[0].step or 0, revision=revision, source="studio_views")
    return _finalize_scene(
        studio,
        kind=StudioViewKind.STORYBOARD,
        title=title,
        run=run,
        compare_run=run,
        baseline_arm="storyboard",
        candidate_arm=storyboard_id,
        seed=seed or (sb_beats[0].trial or ""),
        step=sb_beats[0].step,
        revision=revision,
        badge=f"{len(sb_beats)} BEATS",
        status="ok",
        row_ids=tuple(row_ids),
        root=studio.ir.SectionNode(title=title, subtitle=storyboard_id, child=_lines_node(studio, ir_rows, "beat")),
        cursor=cursor,
        styled_lines=tuple(styled),
        summary={"storyboard_id": storyboard_id, "beat_count": len(sb_beats), "storyboard_json": sb_json},
        width=width,
        height=height,
    )


def _split_arm_steps(recording: Mapping[str, Any], baseline_arm: str, candidate_arm: str, *, seed: str | None = None) -> tuple[list[EpisodeStep], list[EpisodeStep]]:
    if "baseline_steps" in recording or "candidate_steps" in recording:
        base = [s if isinstance(s, EpisodeStep) else episode_step_from_wire(dict(s)) for s in (recording.get("baseline_steps") or ())]
        cand = [s if isinstance(s, EpisodeStep) else episode_step_from_wire(dict(s)) for s in (recording.get("candidate_steps") or ())]
    else:
        all_steps = [s if isinstance(s, EpisodeStep) else episode_step_from_wire(dict(s)) for s in (recording.get("episode_steps") or ())]
        base = [s for s in all_steps if s.arm == baseline_arm]
        cand = [s for s in all_steps if s.arm == candidate_arm]
    if seed is not None:
        base = [s for s in base if s.seed == seed]
        cand = [s for s in cand if s.seed == seed]
    return base, cand


def render_studio_view_spec(
    spec: Mapping[str, Any],
    recording: Mapping[str, Any],
    *,
    width: int = 96,
    height: int = 24,
    revision: int = 0,
    selected_key: str | None = None,
    studio_loader: StudioLoader | None = None,
) -> StudioViewFrame | StudioUnavailable:
    """Dispatch a validated ``synth.glyph-studio-view.v1`` mapping against a recording payload."""
    kind = str(spec["kind"])
    title = str(spec["title"])
    params = spec.get("params") or {}
    run = str(recording.get("run") or recording.get("recording_id") or "run")
    compare_run = str(recording.get("compare_run") or params.get("candidate_source") or run)
    base_arm = str(params.get("baseline_arm") or recording.get("baseline_arm") or "baseline")
    cand_arm = str(params.get("candidate_arm") or recording.get("candidate_arm") or "candidate")
    seed = str(params.get("seed") or selected_key or "")
    if kind == StudioViewKind.ACHIEVEMENT_DIFF.value:
        if "baseline_achievements" in recording or "candidate_achievements" in recording:
            base_ach = dict(recording.get("baseline_achievements") or {})
            cand_ach = dict(recording.get("candidate_achievements") or {})
        else:
            b_steps, c_steps = _split_arm_steps(recording, base_arm, cand_arm)
            base_ach = achievement_sets_from_steps(b_steps)
            cand_ach = achievement_sets_from_steps(c_steps)
        if seeds_filter := params.get("seeds"):
            base_ach = {s: base_ach.get(s) for s in seeds_filter}
            cand_ach = {s: cand_ach.get(s) for s in seeds_filter}
        raw_refs = params.get("rollout_refs") if params.get("rollout_refs") is not None else recording.get("rollout_refs")
        return render_achievement_diff(
            base_ach, cand_ach, run=run, compare_run=compare_run, baseline_arm=base_arm, candidate_arm=cand_arm,
            revision=revision, selected_seed=seed, title=title, width=width, height=height,
            mark_kind=params.get("mark_kind"), rollout_refs=raw_refs, studio_loader=studio_loader,
        )
    if kind in (StudioViewKind.ALIGNED_ROLLOUTS.value, StudioViewKind.STEP_SCRUBBER.value):
        b_steps, c_steps = _split_arm_steps(recording, base_arm, cand_arm, seed=seed)
        pin_kwargs = {
            "expected_baseline_sha256": recording.get("expected_baseline_sha256"),
            "expected_candidate_sha256": recording.get("expected_candidate_sha256"),
            "expected_baseline_ref": recording.get("expected_baseline_ref"),
            "expected_candidate_ref": recording.get("expected_candidate_ref"),
        }
        if kind == StudioViewKind.STEP_SCRUBBER.value:
            ctrl = StudioStepController.create(
                b_steps, c_steps, run=run, compare_run=compare_run, baseline_arm=base_arm, candidate_arm=cand_arm,
                seed=seed, link_group=str(params.get("link_group", "")), initial_step=params.get("step"),
                initial_revision=revision, **pin_kwargs, studio_loader=studio_loader,
            )
            if isinstance(ctrl, StudioUnavailable):
                return ctrl
            return ctrl.render(width=width, height=height, window=int(params.get("window", 12)), map_rows=recording.get("map_rows"), title=title)
        return render_aligned_rollouts(
            b_steps, c_steps, run=run, compare_run=compare_run, baseline_arm=base_arm, candidate_arm=cand_arm,
            seed=seed, cursor_step=params.get("step"), revision=revision, link_group=str(params.get("link_group", "")),
            window=int(params.get("window", 12)), map_rows=recording.get("map_rows"), title=title,
            width=width, height=height, **pin_kwargs, studio_loader=studio_loader,
        )
    if kind == StudioViewKind.FILMSTRIP.value:
        raw_tiles = list(recording.get("tiles") or ())
        if not raw_tiles:
            b_steps, c_steps = _split_arm_steps(recording, base_arm, cand_arm)
            diff = compute_achievement_diff(achievement_sets_from_steps(b_steps), achievement_sets_from_steps(c_steps))
            raw_tiles = [{"seed": r.seed, "missing_milestones": list(r.lost), "badge": f"-{len(r.lost)}" if r.lost else "ok"} for r in diff.rows]
        return render_filmstrip_wall(
            raw_tiles, run=run, compare_run=compare_run, baseline_arm=base_arm, candidate_arm=cand_arm,
            columns=int(params.get("columns", 5)), selected_seed=seed, filter_expr=str(params.get("filter_expr", "all")),
            step=int(params.get("step", 0)), revision=revision, title=title, width=width, height=height, studio_loader=studio_loader,
        )
    if kind == StudioViewKind.HEATMAP.value:
        achievements = list(params.get("achievements") or recording.get("achievements") or ())
        seeds = list(params.get("seeds") or recording.get("seeds") or ())
        matrix = list(recording.get("matrix") or ())
        if not matrix:
            b_steps, c_steps = _split_arm_steps(recording, base_arm, cand_arm)
            cand_ach = dict(recording.get("candidate_achievements") or achievement_sets_from_steps(c_steps))
            seeds = seeds or sorted(cand_ach)
            achievements = achievements or sorted({a for vals in cand_ach.values() if vals for a in vals})
            matrix = [[None if cand_ach.get(s) is None else (1.0 if a in (cand_ach[s] or ()) else 0.0) for s in seeds] for a in achievements]
        return render_achievement_heatmap(
            achievements, seeds, matrix, run=run, compare_run=compare_run, baseline_arm=base_arm, candidate_arm=cand_arm,
            selected_seed=seed, revision=revision, title=title, width=width, height=height, studio_loader=studio_loader,
        )
    if kind == StudioViewKind.STORYBOARD.value:
        return render_storyboard_view(
            str(params.get("storyboard_id") or spec["view_id"]), title, list(params.get("beats") or ()),
            run=run, seed=seed, revision=revision, width=width, height=height, studio_loader=studio_loader,
        )
    raise ValueError(f"unknown_studio_view_kind:{kind!r}")
