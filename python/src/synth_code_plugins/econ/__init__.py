"""Optional first-party Econ pack unifying live studio views, Rune tutoring, and workbench specs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from importlib.resources import files
from itertools import islice
from pathlib import Path
from typing import Any, Final

from .specs import (
    VIEW_IDS,
    build_learn_publish_view_payload,
    build_proof_review_view_payload,
    build_research_view_payload,
    build_view_payload,
    layout_view,
    load_pack_metadata,
    load_view_specs,
    validate_view_payload,
)

__all__ = [
    "PACK",
    "PACK_ROOT",
    "PANELS_LUA_PATH",
    "REQUIRES_CREDENTIALS",
    "SKILL_FILES",
    "VIEW_IDS",
    "build_learn_publish_view_payload",
    "build_proof_review_view_payload",
    "build_research_view_payload",
    "build_view_payload",
    "follow",
    "layout_view",
    "load_pack_metadata",
    "load_panels_lua",
    "load_view_specs",
    "present",
    "read_skill",
    "validate_view_payload",
]

REQUIRES_CREDENTIALS: Final[bool] = False
PACK_ROOT: Final[Path] = Path(__file__).resolve().parent
PANELS_LUA_PATH: Final[Path] = PACK_ROOT / "panels.lua"

SKILL_FILES: Final[tuple[str, ...]] = (
    "intake_novelty.md",
    "resumable_nl.md",
    "statement_review.md",
    "lean_formalization.md",
    "independent_audit.md",
    "manuscript_explanation.md",
    "didactic_review.md",
    "submission_prep.md",
)

_STUDIO_VIEWS: Final[frozenset[str]] = frozenset(
    {"econ-research", "econ-proof-review", "econ-learn-publish", "econ-arrivals"}
)
_WORKBENCH_TO_STUDIO: Final[Mapping[str, str]] = {
    "research": "econ-research",
    "proof_review": "econ-proof-review",
    "learn_publish": "econ-learn-publish",
}

_CACHED_PACK = None


def load_panels_lua() -> str:
    """Read the bundled ``panels.lua`` surface orchestration script as UTF-8 text."""
    return files(__name__).joinpath("panels.lua").read_text(encoding="utf-8")


def read_skill(filename: str) -> str:
    """Read one of the 8 bundled Econ domain skill files by filename."""
    if filename not in SKILL_FILES:
        raise KeyError(f"Unknown econ skill {filename!r}; expected one of {SKILL_FILES}")
    return files(__name__).joinpath("skills", filename).read_text(encoding="utf-8")


def _merge_state(fact: Mapping[str, Any], frame: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(fact) if fact else {}
    if frame:
        merged.update(frame)
    return merged


def _is_studio_snapshot(data: Mapping[str, Any]) -> bool:
    return data.get("schema") == "synth.econ.status.v1"


def present(view: str, fact: Mapping[str, Any], frame: Mapping[str, Any], selected: str | None):
    """Render compact or tabular primitives for all Econ studio and workbench views."""
    from synth_code.views import Pill, Table, TableRow

    from . import panel as _panel

    if view in _STUDIO_VIEWS:
        return _panel.present(view, fact, frame, selected)
    data = _merge_state(fact, frame)
    if view in _WORKBENCH_TO_STUDIO and _is_studio_snapshot(data):
        return _panel.present(_WORKBENCH_TO_STUDIO[view], fact, frame, selected)
    if view == "econ-pill":
        label = str(data.get("trust_state") or data.get("research") or data.get("status") or "ready")
        return Pill("Econ", label)
    if view == "research":
        rows = tuple(
            TableRow(
                (
                    str(item.get("result_id", "")),
                    str(item.get("topic", "")),
                    str(item.get("title", "")),
                ),
                str(item.get("result_id", "")),
            )
            for item in data.get("public_results", ())
            if isinstance(item, Mapping)
        )
        return Table(("Result", "Topic", "Title"), rows)
    if view == "proof_review":
        layers = data.get("trust_layers") if isinstance(data.get("trust_layers"), Mapping) else {}
        rows = tuple(
            TableRow((str(layer), str(status)), str(layer))
            for layer, status in layers.items()
        )
        return Table(("Trust Layer", "State"), rows)
    return Table(
        ("Field", "Value"),
        (
            TableRow(("Document", str(data.get("document_title") or "Untitled")), "document"),
            TableRow(("Trust", str(data.get("trust_state") or "unverified")), "trust"),
            TableRow(
                ("Publication", "ready" if data.get("publication_ready") else "gated"),
                "publication",
            ),
        ),
    )


def _responsive(view: str, fact: Mapping[str, Any], frame: Mapping[str, Any], ctx):
    from synth_code.cells import fit_cells, sanitize_text
    from synth_code.views.model import StyledLine
    from synth_code.views.primitives import render_content

    from . import panel as _panel

    if view in _STUDIO_VIEWS:
        return _panel.responsive(view, fact, frame, ctx)
    data = _merge_state(fact, frame)
    if view in _WORKBENCH_TO_STUDIO and _is_studio_snapshot(data):
        return _panel.responsive(_WORKBENCH_TO_STUDIO[view], fact, frame, ctx)
    if view not in VIEW_IDS:
        rendered = (
            StyledLine(fit_cells(sanitize_text(line.text), ctx.columns), line.style, line.key)
            for line in render_content(present(view, fact, frame, ctx.selected_key), ctx)
        )
        return tuple(islice(rendered, ctx.rows))
    lines = (
        StyledLine(fit_cells(sanitize_text(line_text), ctx.columns), style, key)
        for line_text, style, key in layout_view(view, data, width=ctx.columns)
    )
    return tuple(islice(lines, ctx.rows))


def follow(source, endpoint: str | None = None) -> None:
    """Follow a local Econ dashboard snapshot, or emit a zero-credential ready frame."""
    if endpoint is not None:
        from . import panel as _panel

        return _panel.follow(source, endpoint)
    if source is None:
        return
    source.update(
        {
            "status": "ready",
            "view_id": "research",
            "trust_state": "unverified",
            "stale": False,
        }
    )


def _build_pack():
    global _CACHED_PACK
    if _CACHED_PACK is not None:
        return _CACHED_PACK
    from synth_code_plugins._sdk.pack import load_pack
    from synth_code_plugins._sdk.records import record, sequence, text

    from . import panel as _panel

    obj = {"type": "object"}
    econ_state_schema = record(
        status=text(64),
        view_id=text(32),
        trust_state=text(64),
        stale={"type": "boolean"},
        question=text(512),
        target_path=text(256),
        target_sha256=text(64),
        trust_banner=text(256),
        document_title=text(256),
        publication_ready={"type": "boolean"},
        public_results=sequence(obj, 32),
        target_binding=obj,
        trust_layers=obj,
        witness=obj,
        math_reader=obj,
    )
    backend_schemas = {
        "econ-catalog-input": record(),
        "econ-catalog-output": record(
            ("name", "url", "benchmark_url"),
            name=text(80),
            url=text(256),
            benchmark_url=text(256),
        ),
        "econ-explore-input": record(topic=text(64), query=text(128)),
        "econ-explore-output": record(
            ("results",),
            results=sequence(obj, 32),
            credentials_required={"type": "boolean"},
        ),
        "econ-intake-input": record(
            ("title", "question"),
            title=text(128),
            question=text(1024),
            topic=text(64),
        ),
        "econ-intake-output": record(("session_id", "stage"), session_id=text(64), stage=text(64)),
        "econ-resume-input": record(("session_id",), session_id=text(64)),
        "econ-resume-output": record(("session",), session=obj),
    }
    loaded = load_pack(
        __name__,
        {
            "econ-dashboard": _panel._SCHEMA,
            "target-key": text(256),
            "econ-state": econ_state_schema,
            **backend_schemas,
        },
        present,
        follow,
        tiling="econ-workbench",
        responsive=_responsive,
        launch_receipts=False,
        source_wire_schemas={"econ-dashboard": _panel._wire_schema(_panel._SCHEMA)},
    )
    _CACHED_PACK = replace(loaded, schemas=loaded.schemas | backend_schemas)
    return _CACHED_PACK


def __getattr__(name: str):
    if name == "PACK":
        return _build_pack()
    raise AttributeError(name)
