"""Freeze saved views into a handoff, and read them back out of one."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from .limits import LIMITS
from .notebook_frozen_view import (
    BYTES_MAX,
    FROZEN_PREFIX,
    FrozenError,
    FrozenErrorCode,
    FrozenStage,
    FrozenView,
    decode_frozen,
    describe_age,
    encode_frozen,
    markdown_lines,
)
from .notebook_limited import cut_text
from .notebook_project import NotebookProject, ProjectSnapshot
from .notebook_views_codec import view_revision
from .notebook_views_document import find_view
from .notebook_views_evaluate import evaluate
from .notebook_views_schema import View
from .notebook_views_sources import Resolved
from .notebook_views_state import decode_state, offered_runs, resolve_all
from .notebook_views_store import ViewStore

__all__ = ("FrozenFile", "ViewChoice", "decode_choices", "freeze", "opened_views")

_VIEWS_MAX = LIMITS.notebook_view_freeze_views_max


@dataclass(frozen=True, slots=True)
class ViewChoice:
    """A view as its person has it on screen: the control values and the runs they chose."""

    view_id: str
    values: Mapping[str, object]
    runs: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class FrozenFile:
    path: str
    artifact_id: str
    data: bytes
    markdown: tuple[str, ...]


def _refused(detail: str) -> FrozenError:
    return FrozenError(FrozenErrorCode.INVALID, FrozenStage.FREEZE, detail)


def decode_choices(raw: object) -> tuple[ViewChoice, ...]:
    if not isinstance(raw, list) or len(raw) > _VIEWS_MAX:
        raise _refused(f"choose at most {_VIEWS_MAX} views")
    choices = []
    for item in raw:
        match item:
            case {"view_id": str(view_id), "values": dict(values), "runs": dict(runs), **rest} if not rest:
                choices.append(ViewChoice(view_id, values, runs))
            case _:
                raise _refused("a chosen view has view_id, values and runs")
    if len({choice.view_id for choice in choices}) != len(choices):
        raise _refused("a view is chosen twice")
    return tuple(choices)


def _source(resolved: Resolved) -> dict[str, object]:
    assert resolved.rows is not None
    source = resolved.source
    return {
        "id": source.id, "kind": str(source.kind), "from": source.locator, "digest": source.digest,
        "state": str(resolved.state), "split": resolved.split, "count": len(resolved.rows),
    }


def _exchanged(block: Mapping[str, object]) -> dict[str, object]:
    """A row key can name a column the author left out, and a file link opens nothing elsewhere.

    Exchange v1 carries the observed mean only. Serialize its exact field list so that
    new local statistics neither leak into a handoff nor break older readers.
    """
    if "claim" in block:
        claim = block["claim"]
        assert isinstance(claim, dict)
        fields = ("state", "pairs", "complete", "mean_delta")
        return {**block, "claim": {name: claim[name] for name in fields}}
    if "rows" not in block:
        return dict(block)
    rows = block["rows"]
    assert isinstance(rows, list)
    return {
        **block,
        "rows": [{"key": str(index), "cells": row["cells"], "opens": None} for index, row in enumerate(rows, 1)],
    }


def _frozen(snapshot: ProjectSnapshot, view: View, sources: Mapping[str, Resolved], values, at: datetime) -> FrozenView:
    missing = [item.source.id for item in sources.values() if item.rows is None]
    if missing:
        raise FrozenError(
            FrozenErrorCode.NO_ROWS, FrozenStage.FREEZE, f"no rows were kept for source {missing[0]}"
        )
    return FrozenView(
        view.title, at, snapshot.revision, view_revision(view),
        tuple({"label": control.label, "value": values[control.id]} for control in view.controls),
        tuple(map(_source, sources.values())), tuple(map(_exchanged, evaluate(view, sources, values))),
    )


def freeze(
    project: NotebookProject, owner: Path, snapshot: ProjectSnapshot, choices: Sequence[ViewChoice], at: datetime
) -> tuple[FrozenFile, ...]:
    store = ViewStore(owner, snapshot.project_id)
    files = []
    for choice in choices:
        _, _, view = find_view(snapshot.pages, choice.view_id)
        state = decode_state(
            view, {"values": choice.values, "selected": [], "runs": choice.runs}, 0,
            offered_runs(view, store, choice.view_id),
        )
        sources = resolve_all(project, owner, store, view, state.runs)
        data = encode_frozen(_frozen(snapshot, view, sources, state.values, at))
        if len(data) > BYTES_MAX:
            raise FrozenError(FrozenErrorCode.TOO_LARGE, FrozenStage.FREEZE, f"{cut_text(view.title, LIMITS.notebook_view_name_chars)} has too many rows")
        # Decoding here means a file that this build cannot open is never sent.
        lines = tuple(markdown_lines(decode_frozen(data)))
        name = sha256(choice.view_id.encode()).hexdigest()[:32]
        files.append(FrozenFile(f"{FROZEN_PREFIX}{name}.json", f"view-{name}", data, lines))
    return tuple(files)


def opened_views(files: Mapping[str, bytes], now: datetime | None = None) -> list[dict[str, object]]:
    """Every frozen view of a package with its age on this computer."""
    at = datetime.now(UTC) if now is None else now
    return [
        {"path": path, **(view := decode_frozen(files[path])).wire(), **describe_age(view, at)}
        for path in sorted(files) if path.startswith(FROZEN_PREFIX)
    ]
