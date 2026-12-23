"""Glyph widget compatibility imports for Synth Code view consumers."""

from __future__ import annotations

from dataclasses import dataclass

from synth_glyph.widgets.primitives import (
    TEXT_SCAN_LIMIT,
    Card,
    Content,
    Diff,
    DiffKind,
    DiffLine,
    LogTail,
    Metric,
    Metrics,
    Payload,
    Pill,
    Progress,
    RenderContext,
    SourceSnapshot,
    Table,
    TableRow,
    render_content,
)

__all__ = [
    "TEXT_SCAN_LIMIT",
    "Card",
    "Content",
    "Diff",
    "DiffKind",
    "DiffLine",
    "LogTail",
    "Metric",
    "Metrics",
    "Payload",
    "Pill",
    "Progress",
    "RenderContext",
    "SourceSnapshot",
    "Table",
    "TableRow",
    "TieredRenderContext",
    "render_content",
    "tier_width",
]


@dataclass(frozen=True, slots=True)
class TieredRenderContext(RenderContext):
    """A render context whose host names the width that picks the layout tier.

    A view's width tiers (48/80/96) are terminal widths as the user sees them. A host that
    draws its own chrome around the panel (the full-screen source viewer) passes the
    terminal width here, while ``columns`` stays the real panel width that every line fits.
    """

    tier_columns: int | None = None
    comparison: dict | None = None
    review_criterion: str | None = None
    review_checks: dict | None = None
    inspecting: bool = False

    def __post_init__(self) -> None:
        if self.tier_columns is not None and (
            type(self.tier_columns) is not int or self.tier_columns < self.columns
        ):
            raise ValueError("tier_columns must be an int no smaller than columns")


def tier_width(context: RenderContext) -> int:
    """The width a view keys its layout tier on: the host's tier width, else the panel width."""
    tier = getattr(context, "tier_columns", None)
    return context.columns if tier is None else tier
