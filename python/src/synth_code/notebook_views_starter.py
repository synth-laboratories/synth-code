"""A ready first view for one source, pinned to its current digest."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from .notebook_views_codec import decode_view
from .notebook_views_schema import VIEW_SCHEMA, SourceKind, View
from .notebook_views_sources import CheckState

__all__ = ("starter_view",)

_SOURCE = "source"


def _table(columns: list[str], **rest: object) -> dict[str, object]:
    return {"kind": "table", "source": _SOURCE, "columns": columns, **rest}


def _comparison() -> dict[str, object]:
    outcome = [{"column": "outcome", "op": "eq", "control": "outcome"}]
    order = {"column": "delta", "direction": "asc"}
    return {
        "controls": [{
            "id": "outcome", "kind": "select", "label": "Outcome", "default": None,
            "options": ["improvement", "tie", "regression", "incomplete"],
        }],
        "blocks": [
            {"kind": "comparison", "source": _SOURCE},
            {"kind": "plot", "source": _SOURCE, "mark": "bar", "x": "trial", "y": "delta", "where": outcome, "sort": order},
            _table(["trial", "delta", "outcome", "baseline", "candidate"], where=outcome, sort=order),
        ],
    }


def _cell_output() -> dict[str, object]:
    return {
        "controls": [],
        "blocks": [
            {"kind": "plot", "source": _SOURCE, "mark": "point", "x": "x", "y": "y"},
            _table(["row", "x", "y"], sort={"column": "x", "direction": "asc"}),
        ],
    }


def _parameters() -> dict[str, object]:
    return {"controls": [], "blocks": [_table(["parameter", "type", "value"])]}


def _lean() -> dict[str, object]:
    return {
        "controls": [{
            "id": "check", "kind": "select", "label": "Check", "default": None,
            "options": [str(state) for state in CheckState],
        }],
        "blocks": [{"kind": "lean", "source": _SOURCE, "where": [{"column": "check", "op": "eq", "control": "check"}]}],
    }


def _obligations() -> dict[str, object]:
    return {"controls": [], "blocks": [{"kind": "lean", "source": _SOURCE}]}


_STARTERS: Mapping[SourceKind, Callable[[], dict[str, object]]] = {
    SourceKind.COMPARISON: _comparison,
    SourceKind.CELL_OUTPUT: _cell_output,
    SourceKind.PARAMETERS: _parameters,
    SourceKind.LEAN: _lean,
    SourceKind.LEAN_OBLIGATIONS: _obligations,
}


def starter_view(kind: SourceKind, locator: str, digest: str, title: str) -> View:
    field = "action_id" if kind is SourceKind.CELL_OUTPUT else "path"
    return decode_view({
        "schema": VIEW_SCHEMA, "title": title,
        "sources": [{"id": _SOURCE, "kind": str(kind), field: locator, "digest": digest}],
        **_STARTERS[kind](),
    })
