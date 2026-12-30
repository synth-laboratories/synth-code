"""What an agent gets when the researcher asks about a declaration, or about the error of its check.

It gets the whole declaration, so that an edit can hold the proof, and the error in Lean's words, or
the statement that a witness of its assumptions must prove.
Both come from the stored check. The page names them and cannot supply their text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from synth_code.notebook_lean_assumptions import stored_assumptions
from synth_code.notebook_lean_edit import find_declaration
from synth_code.notebook_lean_lexer import TheoryError
from synth_code.notebook_lean_messages import LeanError, check_errors
from synth_code.notebook_lean_outline import outline
from synth_code.notebook_limited import limited_wire
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_theory_source import read_sources

__all__ = ("CheckError", "error_rows", "question", "resolve_check", "resolve_witness")


@dataclass(frozen=True, slots=True)
class CheckError:
    """One error of a check, and the declaration it stands in."""

    file: str
    declaration: str
    text: str


def _declaration_at(record: Mapping, error: LeanError) -> tuple[str, str] | None:
    """The named declaration in the checked text that holds the error. An error without a place belongs to the target."""
    target = record["preview"]["target"]
    if error.file is None or error.line is None:
        return target["file"], target["name"]
    if (source := record["source_snapshots"].get(error.file)) is None:
        return None
    try:
        items = outline(source).declarations
    except TheoryError:
        return None
    names = [item.name for item in items if item.line <= error.line <= item.end_line and item.name is not None]
    # Two declarations of one name cannot be told apart by it.
    if not names or [item.name for item in items].count(names[-1]) != 1:
        return None
    return error.file, names[-1]


def error_rows(record: Mapping) -> dict[str, list]:
    """The errors of a stored check for the page. ``declaration`` is None where nothing can be handed over."""
    errors, left = check_errors(
        record["status"], record.get("diagnostics") or "", record["preview"]["source_digests"]
    )
    rows = []
    for error in errors:
        place = _declaration_at(record, error)
        rows.append({**asdict(error), "declaration": place[1] if place else None})
    return {"errors": rows, "errors_limited": limited_wire([left])}


def _check_error(project: NotebookProject, record: Mapping, index: object) -> CheckError:
    preview = record["preview"]
    errors, _ = check_errors(record["status"], record.get("diagnostics") or "", preview["source_digests"])
    if type(index) is not int or not 0 <= index < len(errors):
        raise TheoryError("unknown error of this check")
    if (place := _declaration_at(record, errors[index])) is None:
        raise TheoryError("the error stands in no declaration")
    _require_unchanged(project, preview)
    return CheckError(*place, errors[index].text)


def _require_unchanged(project: NotebookProject, preview: Mapping) -> None:
    sources = read_sources(project.root, preview["target"]["file"], preview["dependencies"])
    if {path: hashlib.sha256(data).hexdigest() for path, data in sources.items()} != preview["source_digests"]:
        raise TheoryError("source changed since the check")


def _witness_statement(project: NotebookProject, record: Mapping) -> str:
    """What a witness of the checked theorem must prove, as the check printed it."""
    try:
        found = stored_assumptions(record)
    except ValueError as exc:
        raise TheoryError("the check holds no readable assumptions") from exc
    if found is None or found.statement is None:
        raise TheoryError("the check has no statement for a witness")
    _require_unchanged(project, record["preview"])
    return found.statement


def resolve_check(
    project: NotebookProject, record: Mapping, named: Mapping, *, file: str, declaration: str | None
) -> dict[str, str | int]:
    """The error that ``named`` points to, read again from its check and never taken from the caller."""
    if not {"receipt_id", "error"} <= set(named) <= {"receipt_id", "error", "text"}:
        raise TheoryError("invalid check reference")
    found = _check_error(project, record, named["error"])
    if (found.file, found.declaration) != (file, declaration):
        raise TheoryError("the error stands in another declaration")
    if named.get("text", found.text) != found.text:
        raise TheoryError("the error text differs from its check")
    return {"receipt_id": named["receipt_id"], "error": named["error"], "text": found.text}


def resolve_witness(
    project: NotebookProject, record: Mapping, named: Mapping, *, file: str, declaration: str | None
) -> dict[str, str]:
    """The statement that a witness must prove, read again from its check and never taken from the caller."""
    if not {"receipt_id"} <= set(named) <= {"receipt_id", "text"}:
        raise TheoryError("invalid witness reference")
    target = record["preview"]["target"]
    if (target["file"], target["name"]) != (file, declaration):
        raise TheoryError("the check is of another declaration")
    text = _witness_statement(project, record)
    if named.get("text", text) != text:
        raise TheoryError("the witness statement differs from its check")
    return {"receipt_id": named["receipt_id"], "text": text}


def question(project: NotebookProject, record: Mapping | None, params: Mapping) -> dict[str, object]:
    """The selection to ask about: a declaration by name, an error of the check ``record`` by its place in the
    list, or with ``witness`` the target of ``record`` and the statement that a witness of it must prove."""
    filters: dict[str, object] = {}
    if record is not None and params.get("witness") is True:
        target = record["preview"]["target"]
        file, name = target["file"], target["name"]
        filters["witness"] = {"receipt_id": record["receipt_id"], "text": _witness_statement(project, record)}
    elif record is not None:
        index = params.get("error")
        found = _check_error(project, record, index)
        file, name = found.file, found.declaration
        filters["check"] = {"receipt_id": record["receipt_id"], "error": index, "text": found.text}
    else:
        file, name = params.get("file"), params.get("name")
        if not (isinstance(file, str) and file and isinstance(name, str) and name):
            raise TheoryError("missing file or name")
    data = read_sources(project.root, file, [])[file]
    digest = hashlib.sha256(data).hexdigest()
    if params.get("expected_source_digest", digest) != digest:
        raise TheoryError("file changed since declaration selection")
    text = data.decode("utf-8")
    item = find_declaration(text, name)
    return {
        "kind": "theorem", "target_id": file, "excerpt": text[item.start : item.end], "start": item.start,
        "filters": {"declaration": name, "sha256": digest, "line": item.line, **filters},
    }
