"""The figures an Advisor review states, beside the runtime's own.

The runtime works each figure out from cited evidence and records how the stated one compares
(`src/figures/check.rs`). Both clients draw the row this module returns.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = ["FigureStatus", "FiguresRow", "ReviewFigure", "figures_row", "review_figures", "review_rows"]


class FigureStatus(StrEnum):
    MATCHES = "matches"
    DIFFERS = "differs"
    NOT_COMPUTED = "not_computed"


@dataclass(frozen=True, slots=True)
class ReviewFigure:
    name: str
    stated: str
    status: FigureStatus
    computed: str = ""
    """The runtime's value; empty only when the review never computed the figure."""

    @property
    def line(self) -> str:
        name = self.name.replace("_", " ")
        match self.status:
            case FigureStatus.MATCHES:
                return f"{name} · {self.computed}"
            case FigureStatus.DIFFERS:
                return f"{name} · stated {self.stated} · computed {self.computed}"
            case FigureStatus.NOT_COMPUTED:
                return f"{name} · stated {self.stated} · not computed"


@dataclass(frozen=True, slots=True)
class FiguresRow:
    title: str
    text: str
    wrong: bool


def review_figures(review: Mapping[str, Any]) -> tuple[ReviewFigure, ...]:
    """Decode an `advisor.review.finished` payload. A journal from before figures has none."""
    figures = []
    for row in review.get("figures", ()):
        status = FigureStatus(row["status"])
        computed = "" if status is FigureStatus.NOT_COMPUTED else row["computed"]
        figures.append(ReviewFigure(row["figure"], row["stated"], status, computed))
    return tuple(figures)


def figures_row(review: Mapping[str, Any]) -> FiguresRow | None:
    figures = review_figures(review)
    if not figures:
        return None
    statuses = {figure.status for figure in figures}
    wrong = FigureStatus.DIFFERS in statuses
    title = ("Figure differs" if wrong
             else "Figures not computed" if FigureStatus.NOT_COMPUTED in statuses else "Figures computed")
    return FiguresRow(title, "\n".join(figure.line for figure in figures), wrong)


def review_rows(review: Mapping[str, Any]) -> tuple[tuple[str, str, str], ...]:
    """The transcript rows of a finished review: style, speaker, text."""
    rows = []
    if (figures := figures_row(review)) is not None:
        rows.append(("error" if figures.wrong else "status", f"Advisor · {figures.title}", figures.text))
    if review["message_seq"] is not None:
        rows.append(("status", "Advisor", "Queued for Core"))
    return tuple(rows)
