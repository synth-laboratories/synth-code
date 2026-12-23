"""Withhold a bundled pack's release-gated panels from its declared surface.

A gated panel is dropped with every view on it, every source only those panels follow, and
every schema only those sources reference. The same filter runs where the in-process pack is
built (``load_pack`` callers) and where the public host reads a bundled ``plugin.toml``
(``backend_environment.bundled_backend``), so both list the same surface.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from synth_code.edition import HILLCLIMB_AR_PANELS, HillclimbArPanels

from .contracts import ContractError, Manifest, Refusal, RefusalCode

__all__ = ["GATED_PANELS", "GatedSurface", "gate_manifest", "gated_panels", "refuse_withheld_view"]

# Panels each pack ships only once its release switch is on.
GATED_PANELS: Mapping[str, frozenset[str]] = {"hillclimb": frozenset({"hillclimb-ar-panel"})}


@dataclass(frozen=True, slots=True)
class GatedSurface:
    manifest: Manifest
    withheld_views: frozenset[str]
    withheld_schema_refs: frozenset[str]


def gated_panels(pack: str, ar_panels: HillclimbArPanels = HILLCLIMB_AR_PANELS) -> frozenset[str]:
    if ar_panels is HillclimbArPanels.ON:
        return frozenset()
    return GATED_PANELS.get(pack, frozenset())


def gate_manifest(
    manifest: Manifest, ar_panels: HillclimbArPanels = HILLCLIMB_AR_PANELS
) -> GatedSurface:
    gated = gated_panels(manifest.id, ar_panels)
    if not gated:
        return GatedSurface(manifest, frozenset(), frozenset())
    panels = tuple(panel for panel in manifest.panels if panel.id not in gated)
    followed = {source for panel in panels for source in panel.sources}
    gated_sources = {
        source for panel in manifest.panels if panel.id in gated for source in panel.sources
    }
    sources = tuple(
        source
        for source in manifest.sources
        if source.id in followed or source.id not in gated_sources
    )
    views = tuple(view for view in manifest.views if view.panel not in gated)
    kept_refs = {source.schema_ref for source in sources} | {
        cursor.schema_ref for cursor in manifest.cursors
    }
    withheld_refs = frozenset(
        source.schema_ref
        for source in manifest.sources
        if source not in sources and source.schema_ref not in kept_refs
    )
    return GatedSurface(
        replace(manifest, sources=sources, panels=panels, views=views),
        frozenset(view.id for view in manifest.views if view.panel in gated),
        withheld_refs,
    )


def refuse_withheld_view(pack: str, view: str) -> ContractError:
    return ContractError(
        Refusal(
            RefusalCode.NOT_FOUND,
            pack,
            view,
            "This view's panel is not part of this Synth Code release",
        )
    )
