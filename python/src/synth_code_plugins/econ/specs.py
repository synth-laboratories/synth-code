"""Typed Glyph view specs and payload builders for the optional Econ pack."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from importlib.resources import files
from typing import Any, Final

from synth_code.cells import fit_cells, sanitize_text
from synth_code.views.model import Style

from .backend.src.synth_econ.approvals import VerificationLedger
from .backend.src.synth_econ.explorer import EconSession, PublicResultsExplorer
from .backend.src.synth_econ.math_reader import render_markdown_math
from .backend.src.synth_econ.witness_inspector import (
    COMPILED_ONLY_BANNER,
    WitnessInspectionCard,
)

__all__ = [
    "VIEW_IDS",
    "build_learn_publish_view_payload",
    "build_proof_review_view_payload",
    "build_research_view_payload",
    "build_view_payload",
    "layout_view",
    "load_pack_metadata",
    "load_view_specs",
    "validate_view_payload",
]

VIEW_IDS: Final[tuple[str, ...]] = ("research", "proof_review", "learn_publish")
_REQUIRED_VIEW_KEYS: Final[frozenset[str]] = frozenset({"name", "icon", "role", "pill", "tiers"})
_ALLOWED_TRUST_STATES: Final[frozenset[str]] = frozenset(
    {
        "unverified",
        "compiled_only",
        "semantically_verified",
        "provisional_understanding",
        "timed_credit",
        "human_approved",
        "stale",
    }
)


def _read_views_toml() -> dict[str, Any]:
    raw = files("synth_code_plugins.econ").joinpath("views.toml").read_text(encoding="utf-8")
    return tomllib.loads(raw)


def load_pack_metadata() -> dict[str, Any]:
    """Return the ``[pack]`` metadata block declared in ``views.toml``."""
    doc = _read_views_toml()
    pack = doc.get("pack")
    if not isinstance(pack, dict):
        raise TypeError("econ/views.toml is missing [pack] metadata")
    return dict(pack)


def load_view_specs() -> dict[str, dict[str, Any]]:
    """Load and validate the 3 registered typed Glyph view specs from ``views.toml``."""
    doc = _read_views_toml()
    specs: dict[str, dict[str, Any]] = {}
    for view_id in VIEW_IDS:
        entry = doc.get(view_id)
        if not isinstance(entry, dict):
            raise TypeError(f"econ/views.toml is missing required view [{view_id}]")
        missing = _REQUIRED_VIEW_KEYS - set(entry.keys())
        if missing:
            raise ValueError(f"econ view {view_id!r} missing keys: {sorted(missing)}")
        tiers = entry["tiers"]
        if not isinstance(tiers, dict) or not {"48", "80", "96"} <= set(tiers.keys()):
            raise ValueError(f"econ view {view_id!r} must define 48/80/96 responsive tiers")
        specs[view_id] = dict(entry)
    return specs


def build_research_view_payload(
    *,
    session: EconSession | None = None,
    explorer: PublicResultsExplorer | None = None,
    topic: str | None = None,
    query: str | None = None,
    novelty_matrix: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build a typed ``research`` Glyph view payload (zero credentials required)."""
    spec = load_view_specs()["research"]
    pub = explorer or PublicResultsExplorer()
    public_entries = [entry.to_dict() for entry in pub.list_results(topic=topic, query=query)]
    payload: dict[str, Any] = {
        "schema": "synth.econ.glyph-view.v1",
        "pack": "econ",
        "view_id": "research",
        "title": spec["name"],
        "icon": spec["icon"],
        "kind": "glyph",
        "credentials_required": False,
        "trust_state": "unverified",
        "stale": False,
        "session": session.to_dict() if session is not None else None,
        "question": session.question if session is not None else "",
        "assumptions": list(session.assumptions) if session is not None else [],
        "counterexamples": list(session.counterexamples) if session is not None else [],
        "novelty_matrix": [dict(row) for row in novelty_matrix],
        "public_results": public_entries,
        "widgets": {
            "public-explorer": {
                "count": len(public_entries),
                "topics": list(pub.topics()),
                "entries": public_entries,
            },
            "novelty-matrix": {"rows": [dict(row) for row in novelty_matrix]},
            "assumption-tracker": {
                "assumptions": list(session.assumptions) if session is not None else [],
                "counterexamples": list(session.counterexamples) if session is not None else [],
            },
        },
    }
    return validate_view_payload(payload)


def build_proof_review_view_payload(
    ledger: VerificationLedger,
    *,
    witness_card: WitnessInspectionCard | None = None,
    audit_log: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build a typed ``proof_review`` Glyph view payload enforcing 5-way trust separation."""
    spec = load_view_specs()["proof_review"]
    primary_trust = ledger.primary_trust_state()
    banner = (
        "STALE / INVALIDATED — target statement modified; downstream checks invalidated."
        if ledger.stale
        else (
            COMPILED_ONLY_BANNER
            if ledger.is_compiled_only
            else "Semantic verification and publication approval are tracked independently."
        )
    )
    invalidation_graph = {
        "target_path": ledger.binding.target_path,
        "pinned_sha256": ledger.binding.sha256,
        "observed_sha256": ledger.observed_sha256,
        "stale": ledger.stale,
        "downstream_nodes": [
            {
                "node": "lean_replay",
                "status": "invalidated" if ledger.compilation.invalidated else ledger.compilation.status.value,
            },
            {
                "node": "independent_audit",
                "status": ledger.semantic_verification.status.value,
            },
            {
                "node": "didactic_review",
                "status": ledger.provisional_understanding.status.value,
            },
            {
                "node": "human_publication_approval",
                "status": ledger.human_publication_approval.status.value,
            },
        ],
        "history": [event.to_dict() for event in ledger.invalidation_history],
    }
    payload: dict[str, Any] = {
        "schema": "synth.econ.glyph-view.v1",
        "pack": "econ",
        "view_id": "proof_review",
        "title": spec["name"],
        "icon": spec["icon"],
        "kind": "glyph",
        "credentials_required": False,
        "trust_state": primary_trust,
        "trust_banner": banner,
        "stale": ledger.stale,
        "target_binding": ledger.binding.to_dict(),
        "trust_layers": ledger.trust_layers_summary(),
        "compilation": ledger.compilation.to_dict(),
        "semantic_verification": ledger.semantic_verification.to_dict(),
        "audit_log": [dict(entry) for entry in audit_log],
        "witness": witness_card.to_glyph_payload() if witness_card is not None else None,
        "invalidation_graph": invalidation_graph,
        "widgets": {
            "approval-binding": ledger.binding.to_dict(),
            "witness-inspector": witness_card.to_glyph_payload() if witness_card is not None else None,
            "invalidation-graph": invalidation_graph,
        },
    }
    return validate_view_payload(payload)


def build_learn_publish_view_payload(
    ledger: VerificationLedger,
    *,
    title: str,
    markdown_body: str,
    explanation_summary: str = "",
    change_log: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a typed ``learn_publish`` Glyph view payload with zero-CDN local MathML."""
    spec = load_view_specs()["learn_publish"]
    rendered_math = render_markdown_math(markdown_body)
    didactic = ledger.provisional_understanding
    stage_labels = (
        (1, "Setup & Primitives"),
        (2, "Core Mechanism"),
        (3, "Proof Walkthrough"),
        (4, "Independent Teach-Back"),
        (5, "Mandatory Counterfactual"),
    )
    didactic_checklist = [
        {
            "stage": idx,
            "label": label,
            "completed": idx in didactic.completed_stages and not ledger.stale,
        }
        for idx, label in stage_labels
    ]
    publication_ready = (
        not ledger.stale
        and ledger.is_semantically_verified
        and ledger.is_human_approved
    )
    payload: dict[str, Any] = {
        "schema": "synth.econ.glyph-view.v1",
        "pack": "econ",
        "view_id": "learn_publish",
        "title": spec["name"],
        "icon": spec["icon"],
        "kind": "glyph",
        "credentials_required": False,
        "trust_state": ledger.primary_trust_state(),
        "stale": ledger.stale,
        "document_title": title.strip(),
        "explanation_summary": explanation_summary.strip(),
        "math_reader": rendered_math.to_dict(),
        "change_log": [str(item) for item in change_log],
        "trust_layers": ledger.trust_layers_summary(),
        "didactic_review": {
            "status": didactic.status.value,
            "counterfactual_passed": didactic.counterfactual_passed,
            "stages": didactic_checklist,
            "notes": didactic.notes,
        },
        "timed_credit": ledger.timed_credit.to_dict(),
        "human_publication_approval": ledger.human_publication_approval.to_dict(),
        "publication_ready": publication_ready,
        "widgets": {
            "local-math-reader": rendered_math.to_dict(),
            "didactic-checklist": {
                "status": didactic.status.value,
                "stages": didactic_checklist,
            },
            "publication-gates": {
                "publication_ready": publication_ready,
                "stale": ledger.stale,
                "trust_layers": ledger.trust_layers_summary(),
            },
        },
    }
    return validate_view_payload(payload)


def build_view_payload(view_id: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch to the typed Glyph view payload builder for ``view_id``."""
    if view_id == "research":
        return build_research_view_payload(**kwargs)
    if view_id == "proof_review":
        return build_proof_review_view_payload(**kwargs)
    if view_id == "learn_publish":
        return build_learn_publish_view_payload(**kwargs)
    raise ValueError(f"Unknown econ view_id {view_id!r}; expected one of {VIEW_IDS}")


def validate_view_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate required structural invariants on a typed Econ Glyph view payload."""
    view_id = payload.get("view_id")
    if view_id not in VIEW_IDS:
        raise ValueError(f"Invalid view_id {view_id!r}")
    if payload.get("kind") != "glyph":
        raise ValueError("Econ view payload must declare kind='glyph'")
    trust_state = payload.get("trust_state")
    if trust_state not in _ALLOWED_TRUST_STATES:
        raise ValueError(f"Invalid trust_state {trust_state!r}")
    if not isinstance(payload.get("widgets"), Mapping):
        raise TypeError("Econ view payload must include a widgets mapping")
    return dict(payload)


def layout_view(
    view_id: str,
    data: Mapping[str, Any],
    *,
    width: int = 80,
) -> list[tuple[str, Style, str | None]]:
    """Render width-safe styled lines for any of the three Econ Glyph views."""
    spec = load_view_specs().get(view_id, {"name": view_id, "icon": "◇"})
    heading = f"{spec['icon']} Econ · {spec['name']}"
    lines: list[tuple[str, Style, str | None]] = [
        (fit_cells(sanitize_text(heading), width), Style.HEADING, None)
    ]
    trust_state = str(data.get("trust_state") or "unverified")
    stale = bool(data.get("stale", False))
    badge_style = Style.WARNING if stale or trust_state == "compiled_only" else Style.NORMAL
    lines.append((fit_cells(sanitize_text(f"Trust   {trust_state}"), width), badge_style, None))

    if view_id == "research":
        question = str(data.get("question") or "Zero-credential public explorer")
        lines.append((fit_cells(sanitize_text(f"Topic   {question}"), width), Style.NORMAL, None))
        results = data.get("public_results") or ()
        lines.append(
            (fit_cells(sanitize_text(f"Public  {len(results)} benchmark results"), width), Style.NORMAL, None)
        )
    elif view_id == "proof_review":
        binding = data.get("target_binding") or {}
        target = str(binding.get("target_path") or "unpinned")
        short_sha = str(binding.get("short_sha256") or "none")
        lines.append(
            (fit_cells(sanitize_text(f"Target  {target} ({short_sha})"), width), Style.NORMAL, target)
        )
        banner = str(data.get("trust_banner") or COMPILED_ONLY_BANNER)
        lines.append((fit_cells(sanitize_text(f"Notice  {banner}"), width), badge_style, None))
        witness = data.get("witness")
        if isinstance(witness, Mapping):
            for line in witness.get("summary_lines", ()):
                lines.append((fit_cells(sanitize_text(str(line)), width), Style.NORMAL, None))
    elif view_id == "learn_publish":
        doc_title = str(data.get("document_title") or "Manuscript Reader")
        lines.append((fit_cells(sanitize_text(f"Draft   {doc_title}"), width), Style.NORMAL, None))
        reader = data.get("math_reader") or {}
        math_count = int(reader.get("math_block_count", 0)) if isinstance(reader, Mapping) else 0
        lines.append(
            (
                fit_cells(sanitize_text(f"MathML  {math_count} local expressions (zero CDN)"), width),
                Style.NORMAL,
                None,
            )
        )
        ready = bool(data.get("publication_ready", False))
        lines.append(
            (
                fit_cells(sanitize_text(f"Gate    {'ready' if ready else 'gated'}"), width),
                Style.NORMAL if ready else Style.WARNING,
                None,
            )
        )
    return lines
