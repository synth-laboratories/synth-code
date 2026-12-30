"""Resolve a view's sources to typed rows through the existing notebook functions.

A source is pinned by digest. When the live data no longer matches, the rows kept from the
last matching read stay on screen and the source says why it is not current.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from . import notebook_access as access
from . import notebook_experiment as experiment
from . import notebook_theory as theory
from .notebook_policy import PolicyError, Refusal, pin_input
from .notebook_project import NotebookProject
from .notebook_theory_epistemic import AxiomState, CompileState, CorrespondenceState
from .notebook_views_schema import (
    Column,
    Scalar,
    Source,
    SourceKind,
    ViewError,
    ViewErrorCode,
    ViewStage,
    bare_digest,
    finite,
)
from .notebook_views_store import ViewStore, dump

__all__ = (
    "Absence",
    "CheckState",
    "Claim",
    "ClaimState",
    "Location",
    "ReaderGrant",
    "Resolved",
    "Row",
    "SourceState",
    "authorize_sources",
    "live_digest",
    "resolve",
    "source_paths",
)


class Absence(StrEnum):
    """Why a cell has no value. Never written as zero."""

    FAILED = "failed"
    MISSING = "missing"
    INCOMPLETE = "incomplete"
    UNREPORTED = "unreported"


class SourceState(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    MISSING = "missing"
    INPUTS_CHANGED = "inputs_changed"
    UNFINISHED = "unfinished"


class CheckState(StrEnum):
    UNCHECKED = "unchecked"
    CHECKED = "checked"
    STALE = "stale"
    USES_SORRY = "uses_sorry"
    UNAPPROVED_AXIOMS = "unapproved_axioms"
    FAILED = "failed"
    REFUSED = "refused"
    LIMITED = "limited"
    CANCELLED = "cancelled"
    IN_DOUBT = "in_doubt"
    UNCONFIRMED = "unconfirmed"
    UNAVAILABLE = "unavailable"


_REVIEW_STALE = "stale"
_COMPILED_AXIOMS = {
    AxiomState.CLEAN: CheckState.CHECKED,
    AxiomState.SORRY: CheckState.USES_SORRY,
    AxiomState.UNAPPROVED: CheckState.UNAPPROVED_AXIOMS,
    AxiomState.UNVERIFIED: CheckState.UNCONFIRMED,
}


class ClaimState(StrEnum):
    IMPROVEMENT = "improvement"
    REGRESSION = "regression"
    NO_CHANGE = "no_change"
    INCONCLUSIVE = "inconclusive"
    REPORTED = "reported_summary"


@dataclass(frozen=True, slots=True)
class Location:
    file: str
    line: int


@dataclass(frozen=True, slots=True)
class Row:
    key: str
    cells: Mapping[Column, Scalar | Absence]
    opens: Location | None


@dataclass(frozen=True, slots=True)
class Claim:
    """What the saved comparison supports. ``mean_delta`` is absent unless it is paired."""

    state: ClaimState
    pairs: int
    complete: int
    mean_delta: int | float | None
    standard_error: int | float | None = None
    paired_interval: Mapping[str, object] | None = None
    reported_ci: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class Resolved:
    source: Source
    state: SourceState
    live: str | None
    rows: tuple[Row, ...] | None
    split: str | None
    claim: Claim | None


@dataclass(frozen=True, slots=True)
class ReaderGrant:
    """The agent identity a trusted caller bound, never one an agent supplied."""

    agent_id: str
    grant_id: str


@dataclass(frozen=True, slots=True)
class _Read:
    rows: tuple[Row, ...]
    split: str | None = None
    claim: Claim | None = None
    state: SourceState = SourceState.CURRENT


def _source_invalid(source: Source, cause: BaseException | None) -> ViewError:
    return ViewError(
        ViewErrorCode.SOURCE_INVALID, ViewStage.RESOLVE, f"{source.kind} source {source.id} could not be read",
        cause=None if cause is None else type(cause).__name__,
    )


def source_paths(project: NotebookProject, owner: Path, source: Source) -> tuple[str, ...]:
    """Every project file whose content a reader of this source can learn."""
    if source.kind is not SourceKind.CELL_OUTPUT:
        return (source.locator,)
    report = _cell(project, owner, source)
    return tuple(str(pin["relative_path"]) for pin in report["request"]["inputs"])


def authorize_sources(
    project: NotebookProject, owner: Path, sources: Iterable[Source], reader: ReaderGrant
) -> None:
    """One unreadable source refuses the whole view. The refusal never says which one."""
    refusal = ViewError(ViewErrorCode.REFUSED, ViewStage.AUTHORIZE, "a source is outside the grant")
    for source in sources:
        try:
            paths = source_paths(project, owner, source)
        except ViewError:
            raise refusal from None
        if not paths:
            raise refusal
        for path in paths:
            try:
                access.check_dispatch(project, owner, reader.agent_id, reader.grant_id, path)
            except access.AccessError:
                raise refusal from None


def live_digest(project: NotebookProject, owner: Path, source: Source) -> str | None:
    """``None`` when the file or the run is gone."""
    if source.kind is SourceKind.CELL_OUTPUT:
        return f"sha256:{_cell(project, owner, source)['output_digest']}"
    try:
        return f"sha256:{pin_input(project.root, source.locator).sha256}"
    except PolicyError as exc:
        if exc.code is Refusal.INPUT_UNAVAILABLE:
            return None
        raise _source_invalid(source, exc) from exc


def resolve(project: NotebookProject, owner: Path, store: ViewStore, source: Source) -> Resolved:
    live = live_digest(project, owner, source)
    if live == source.digest:
        read = _READERS[source.kind](project, owner, source)
        store.keep_rows(_kept_name(source), source.digest, _dump_read(read))
        return Resolved(source, read.state, live, read.rows, read.split, read.claim)
    state = SourceState.MISSING if live is None else SourceState.STALE
    kept = store.kept_rows(_kept_name(source), source.digest)
    if kept is None:
        return Resolved(source, state, live, None, None, None)
    read = _load_read(kept)
    rows = tuple(map(_outdated, read.rows)) if source.kind is SourceKind.LEAN else read.rows
    return Resolved(source, state, live, rows, read.split, read.claim)


def _outdated(row: Row) -> Row:
    """A check or a review of an earlier file is not a check of this one."""
    cells = dict(row.cells)
    if cells[Column.CHECK] != CheckState.UNCHECKED:
        cells[Column.CHECK] = str(CheckState.STALE)
    if cells[Column.REVIEW] != CorrespondenceState.UNREVIEWED:
        cells[Column.REVIEW] = _REVIEW_STALE
    return Row(row.key, cells, row.opens)


def _kept_name(source: Source) -> str:
    return f"{source.kind}:{source.locator}"


def _comparison(project: NotebookProject, owner: Path, source: Source) -> _Read:
    try:
        saved = experiment.handle(project, owner, "compare", {"source_path": source.locator})
        matrix = experiment.handle(project, owner, "compare_runs", {"source_path": source.locator})
    except (ValueError, KeyError, TypeError) as exc:
        raise _source_invalid(source, exc) from exc
    if {saved["source_digest"], matrix["source_digest"]} != {bare_digest(source.digest)}:
        raise ViewError(ViewErrorCode.SOURCE_CHANGED, ViewStage.RESOLVE, "comparison changed while it was read")
    return _Read(
        tuple(_trial(item) for item in matrix["trial_matrix"]),
        saved["slice"] if isinstance(saved["slice"], str) else None,
        _claim(saved),
    )


def _claim(saved: Mapping[str, object]) -> Claim:
    pairs, complete, mean = saved["denominator"], saved["complete_pairs"], saved["mean_delta"]
    if type(pairs) is not int or type(complete) is not int or not (mean is None or finite(mean)):
        raise ViewError(ViewErrorCode.SOURCE_INVALID, ViewStage.RESOLVE, "comparison counts are not whole numbers")
    status = saved["comparison_status"]
    if status == "reported_summary":
        return Claim(ClaimState.REPORTED, pairs, complete, mean)  # type: ignore[arg-type]
    if status != "paired" or mean is None or not isinstance(saved["slice"], str):
        return Claim(ClaimState.INCONCLUSIVE, pairs, complete, None)
    assert isinstance(mean, (int, float))
    state = ClaimState.IMPROVEMENT if mean > 0 else ClaimState.REGRESSION if mean < 0 else ClaimState.NO_CHANGE
    # Keep reported and calculated intervals distinct. They describe every
    # paired observation, even while the view shows a subset of the rows.
    return Claim(state, pairs, complete, mean, saved["standard_error"],  # type: ignore[arg-type]
                 saved.get("paired_interval"), saved.get("reported_ci"))  # type: ignore[arg-type]


_TRIAL_STATUS = {"failed": Absence.FAILED, "missing": Absence.MISSING}


def _trial(item: Mapping[str, object]) -> Row:
    def score(arm: str) -> Scalar | Absence:
        value = item[f"{arm}_score"]
        if finite(value):
            return value  # type: ignore[return-value]
        return _TRIAL_STATUS.get(str(item[f"{arm}_status"]), Absence.UNREPORTED)

    delta, world, seed = item["delta"], item["world"], item["seed"]
    return Row(
        str(item["trial_id"]),
        {
            Column.TRIAL: str(item["trial_id"]),
            Column.WORLD: world if isinstance(world, str) else Absence.UNREPORTED,
            Column.SEED: Absence.UNREPORTED if seed is None else str(seed),
            Column.BASELINE: score("baseline"),
            Column.CANDIDATE: score("candidate"),
            Column.DELTA: delta if finite(delta) else Absence.INCOMPLETE,  # type: ignore[dict-item]
            Column.OUTCOME: str(item["direction"]),
        },
        None,
    )


def _cell(project: NotebookProject, owner: Path, source: Source) -> dict:
    try:
        return experiment.handle(project, owner, "cell_status", {"action_id": source.locator})
    except ValueError as exc:
        raise _source_invalid(source, exc) from exc


def _cell_output(project: NotebookProject, owner: Path, source: Source) -> _Read:
    report = _cell(project, owner, source)
    rows = tuple(
        Row(item["id"], {Column.ROW: item["id"], Column.X: item["x"], Column.Y: item["y"]}, None)
        for item in report["rows"]
    )
    if report["status"] != "succeeded":
        return _Read(rows, state=SourceState.UNFINISHED)
    return _Read(rows, state=SourceState.INPUTS_CHANGED if report["stale"] else SourceState.CURRENT)


def _parameters(project: NotebookProject, owner: Path, source: Source) -> _Read:
    try:
        report = experiment.handle(project, owner, "parameters_preview", {"parameters_path": source.locator})
    except (ValueError, OSError) as exc:
        raise _source_invalid(source, exc) from exc
    if report["sha256"] != bare_digest(source.digest):
        raise ViewError(ViewErrorCode.SOURCE_CHANGED, ViewStage.RESOLVE, "parameters changed while they were read")
    rows = []
    for field in report["fields"]:
        value = field["value"]
        scalar = type(value) is bool or finite(value) or isinstance(value, str)
        cells: dict[Column, Scalar | Absence] = {
            Column.PARAMETER: field["key"],
            Column.TYPE: field["type"],
            Column.VALUE: value if scalar else Absence.UNREPORTED if value is None else dump(value),
        }
        rows.append(Row(field["key"], cells, None))
    return _Read(tuple(rows))


def _lean(project: NotebookProject, owner: Path, source: Source) -> _Read:
    try:
        found = theory.handle(project, owner, "declarations", {"file": source.locator})["declarations"]
        receipts = theory.handle(project, owner, "list", {})["receipts"]
    except (ValueError, OSError) as exc:
        raise _source_invalid(source, exc) from exc
    if any(item["source_digest"] != bare_digest(source.digest) for item in found):
        raise ViewError(ViewErrorCode.SOURCE_CHANGED, ViewStage.RESOLVE, "Lean file changed while it was read")
    return _Read(tuple(_declaration(item, receipts) for item in found))


def _declaration(item: Mapping[str, object], receipts: list[dict]) -> Row:
    file, name, line = str(item["file"]), str(item["name"]), item["line"]
    if type(line) is not int:
        raise ViewError(ViewErrorCode.SOURCE_INVALID, ViewStage.RESOLVE, "declaration line is not a whole number")
    own = sorted(
        (r for r in receipts if (r["preview"]["target"]["file"], r["preview"]["target"]["name"]) == (file, name)),
        key=lambda r: str(r["created_at"]),
    )
    check = _check_state(own[-1]) if own else CheckState.UNCHECKED
    return Row(
        name,
        {
            Column.DECLARATION: name,
            Column.KIND: str(item["kind"]),
            Column.LINE: line,
            Column.STATEMENT: str(item["statement"]),
            Column.CHECK: str(check),
            Column.REVIEW: _review_state(own, check),
        },
        Location(file, line),
    )


def _check_state(receipt: Mapping[str, dict]) -> CheckState:
    """Checked needs a current compile, clean axioms and a receipt that says checked."""
    summary = receipt["epistemic_summary"]
    compiled = CompileState(summary["compiles"]["state"])
    if compiled is not CompileState.COMPILED:
        return CheckState(str(compiled))
    state = _COMPILED_AXIOMS[AxiomState(summary["axioms"]["state"])]
    if state is CheckState.CHECKED and receipt["status"] != "checked":
        return CheckState.UNCONFIRMED
    return state


def _review_state(receipts: list[dict], check: CheckState) -> str:
    """A judgement belongs to one receipt. A newer receipt or statement leaves it stale."""
    reviewed = [r for r in receipts if r["epistemic_summary"]["correspondence"]["reviewed"]]
    if not reviewed:
        return str(CorrespondenceState.UNREVIEWED)
    if reviewed[-1] is not receipts[-1] or check is not CheckState.CHECKED:
        return _REVIEW_STALE
    return str(CorrespondenceState(reviewed[-1]["epistemic_summary"]["correspondence"]["state"]))


def _obligations(project: NotebookProject, owner: Path, source: Source) -> _Read:
    try:
        items = theory.handle(project, owner, "obligations", {})["items"]
    except (ValueError, OSError) as exc:
        raise _source_invalid(source, exc) from exc
    rows = []
    for item in items:
        if item["file"] != source.locator:
            continue
        line, name = item["line"], item["declaration"]
        cells: dict[Column, Scalar | Absence] = {
            Column.OBLIGATION: item["label"],
            Column.KIND: item["kind"],
            Column.STATUS: item["status"],
            Column.DECLARATION: name if isinstance(name, str) else Absence.UNREPORTED,
            Column.LINE: line if type(line) is int else Absence.UNREPORTED,
        }
        rows.append(Row(item["id"], cells, Location(source.locator, line) if type(line) is int else None))
    return _Read(tuple(rows))


_READERS = {
    SourceKind.COMPARISON: _comparison,
    SourceKind.CELL_OUTPUT: _cell_output,
    SourceKind.PARAMETERS: _parameters,
    SourceKind.LEAN: _lean,
    SourceKind.LEAN_OBLIGATIONS: _obligations,
}


def _dump_read(read: _Read) -> str:
    claim = read.claim
    return dump({
        "rows": [
            {
                "key": row.key,
                "cells": {
                    str(column): {"absent": str(value)} if isinstance(value, Absence) else {"value": value}
                    for column, value in row.cells.items()
                },
                "opens": None if row.opens is None else [row.opens.file, row.opens.line],
            }
            for row in read.rows
        ],
        "split": read.split,
        "claim": None if claim is None else [str(claim.state), claim.pairs, claim.complete, claim.mean_delta,
                                           claim.standard_error, claim.paired_interval, claim.reported_ci],
    })


def _load_read(raw: str) -> _Read:
    try:
        data = json.loads(raw)
        rows = tuple(
            Row(
                row["key"],
                {
                    Column(column): Absence(cell["absent"]) if "absent" in cell else cell["value"]
                    for column, cell in row["cells"].items()
                },
                None if row["opens"] is None else Location(*row["opens"]),
            )
            for row in data["rows"]
        )
        stored = data["claim"]
        claim = None if stored is None else Claim(ClaimState(stored[0]), *stored[1:])
        # Older snapshots calculated identical endpoints for a constant difference.
        # Only change the projection. Keep the stored bytes and any reported interval.
        if claim is not None and claim.standard_error == 0 and claim.paired_interval is not None:
            claim = replace(claim, paired_interval=None)
        return _Read(rows, data["split"], claim)
    except (ValueError, KeyError, TypeError) as exc:
        raise ViewError(
            ViewErrorCode.STORAGE, ViewStage.STORE, "kept rows are damaged", cause=type(exc).__name__
        ) from exc
