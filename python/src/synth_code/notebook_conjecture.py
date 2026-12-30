"""Inert proof plans and revision-bound Lean references for notebook blocks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, replace
from enum import StrEnum

from .limits import LIMITS
from .notebook_lean_assumptions import WitnessTarget
from .notebook_outline import block_metadata
from .notebook_project import NotebookProject
from .notebook_theory_source import TheoryError, locate, read_sources

__all__ = ("DeclarationRole", "handle", "validate_notes", "witnessed_by")

_FIELDS = ("scope", "quantifiers", "definitions", "sketch", "obligations")


class DeclarationRole(StrEnum):
    """What a linked Lean declaration is to its claim.

    A witness link can name a theorem as ``witness_of``. The declaration then has to state that the
    assumptions of that theorem can hold together, and its check compares the two.
    """

    TARGET = "target"
    RESTRICTION = "restriction"
    LEMMA = "lemma"
    DEFINITION = "definition"
    WITNESS = "witness"
    COUNTEREXAMPLE = "counterexample"
    ALTERNATIVE = "alternative"


_MAX_LINKS = LIMITS.notebook_conjecture_max_links
_MAX_NOTES = LIMITS.notebook_conjecture_max_notes


def validate_notes(fields: dict) -> dict:
    if not isinstance(fields, dict) or fields.keys() - set(_FIELDS):
        raise TheoryError("unknown proof note field")
    if any(not isinstance(text, str) or "\0" in text for text in fields.values()):
        raise TheoryError("invalid proof note text")
    if sum(len(value) for value in fields.values()) > _MAX_NOTES:
        raise TheoryError("proof notes exceed limit")
    return {key: fields.get(key, "") for key in _FIELDS}


def _resolve(project, link):
    file, name = link.get("file"), link.get("name")
    if not isinstance(file, str) or not isinstance(name, str):
        raise TheoryError("invalid declaration reference")
    sources = read_sources(project.root, file, [])
    return locate(file, sources[file], name)


def witnessed_by(links: Iterable[object], file: str, name: str) -> tuple[WitnessTarget, ...]:
    """The theorems that LINKS name the declaration NAME of FILE as the witness of."""
    named = (
        link.get("witness_of")
        for link in links
        if isinstance(link, dict)
        and (link.get("file"), link.get("name"), link.get("role")) == (file, name, DeclarationRole.WITNESS)
    )
    return tuple(dict.fromkeys(WitnessTarget(item["file"], item["name"]) for item in named if _is_place(item)))


def _is_place(value: object) -> bool:
    return isinstance(value, dict) and set(value) == {"file", "name"} and all(
        isinstance(item, str) for item in value.values()
    )


def _witness_of(project, reference) -> dict[str, dict[str, str]]:
    """The theorem that a witness link names, as the field that the link keeps. Older links have none."""
    named = reference.get("witness_of")
    if named is None:
        return {}
    if reference["role"] != DeclarationRole.WITNESS or not _is_place(named):
        raise TheoryError("only a witness names a theorem, by its file and name")
    if (named["file"], named["name"]) == (reference.get("file"), reference.get("name")):
        raise TheoryError("a theorem is not its own witness")
    if _resolve(project, named).kind not in {"theorem", "lemma"}:
        raise TheoryError("a witness is of a theorem or lemma")
    return {"witness_of": {"file": named["file"], "name": named["name"]}}


def _link(project, reference):
    if not isinstance(reference, dict) or reference.get("role") not in tuple(DeclarationRole):
        raise TheoryError("unknown declaration role")
    declaration = _resolve(project, reference)
    if declaration.statement != reference.get(
        "statement"
    ) or declaration.source_digest != reference.get("source_digest"):
        raise TheoryError("Lean declaration changed before linking")
    link = {**asdict(declaration), "role": reference["role"], **_witness_of(project, reference)}
    link["dependencies"] = list(declaration.dependencies)
    link["id"] = hashlib.sha256(json.dumps(link, sort_keys=True).encode()).hexdigest()
    return link


def _view(project, link):
    # References survive moves and edits as historical data. Never retarget by suffix.
    statement = None
    try:
        live = _resolve(project, link)
        state = "current"
        if live.statement != link["statement"]:
            state, statement = "statement changed", live.statement
        elif live.source_digest != link["source_digest"] or live.line != link["line"]:
            state = "source changed"
    except TheoryError as error:
        state = "ambiguous" if "ambiguous" in str(error) else "unavailable"
    except (ValueError, OSError):
        state = "unavailable"
    return {**link, "state": state, "current_statement": statement}


def _without(links: list[dict], identity: object) -> list[dict]:
    remaining = [item for item in links if item["id"] != identity]
    if len(remaining) != len(links) - 1:
        raise TheoryError("unknown or ambiguous declaration link")
    return remaining


def handle(project: NotebookProject, action: str, params: dict) -> dict:
    snapshot = project.read()
    located = next(
        (
            (page, block)
            for page in snapshot.pages
            for block in page.blocks
            if block.id == params.get("block_id")
        ),
        None,
    )
    if located is None:
        raise TheoryError("unknown conjecture block")
    page, block = located
    data = block_metadata(block)
    fields = validate_notes(data.get("proof_notes", {}))
    links = data.get("declaration_links", [])
    if (
        not isinstance(links, list)
        or len(links) > _MAX_LINKS
        or any(
            not isinstance(link, dict)
            or link.get("role") not in tuple(DeclarationRole)
            or not all(
                isinstance(link.get(k), str)
                for k in ("id", "file", "name", "statement", "source_digest")
            )
            or type(link.get("line")) is not int
            for link in links
        )
    ):
        raise TheoryError("invalid stored declaration links")
    if action == "notes":
        return {
            "block_id": block.id,
            "page_id": page.id,
            "revision": snapshot.revision,
            "notes": fields,
            "links": [_view(project, entry) for entry in links],
        }
    if action != "save_notes" or params.get("expected_revision") != snapshot.revision:
        raise TheoryError("conjecture changed before save")
    if "notes" in params:
        data["proof_notes"] = validate_notes(params["notes"])
    if "link" in params and "unlink" in params:
        raise TheoryError("change one reference at a time")
    if "replaces" in params and "link" not in params:
        raise TheoryError("a replaced reference needs its successor")
    if "link" in params:
        new = _link(project, params["link"])
        if "replaces" in params:
            old = next((item for item in links if item["id"] == params["replaces"]), None)
            links = _without(links, params["replaces"])
            if any(old.get(key) != new.get(key) for key in ("file", "name", "role", "witness_of")):
                raise TheoryError("a reference is replaced by the same declaration only")
        if new not in links:
            if len(links) >= _MAX_LINKS:
                raise TheoryError("too many declaration links")
            links.append(new)
    if "unlink" in params:
        links = _without(links, params["unlink"])
    data["declaration_links"] = links
    question = data.get("question")
    if isinstance(question, dict) and isinstance(question.get("attachments"), list):
        # Preserve non-Lean attachments and the parent's independent open/closed decision.
        attachments = [
            attachment
            for attachment in question["attachments"]
            if not (
                isinstance(attachment, dict)
                and attachment.get("kind") == "proof"
                and str(attachment.get("reference", "")).startswith("lean-link:")
            )
        ]
        attachments.extend(
            {"kind": "proof", "reference": "lean-link:" + item["id"]} for item in links
        )
        question["attachments"] = attachments
    metadata = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(metadata) > 65536:
        raise TheoryError("claim metadata exceeds limit")
    if metadata != block.metadata:
        edited = replace(block, metadata=metadata)
        changed = replace(
            page, blocks=tuple(edited if b.id == block.id else b for b in page.blocks)
        )
        snapshot = project.save(
            snapshot.revision,
            title=snapshot.title,
            pages=tuple(changed if p.id == page.id else p for p in snapshot.pages),
        )
    return {"revision": snapshot.revision, "block_id": block.id, "page_id": page.id}
