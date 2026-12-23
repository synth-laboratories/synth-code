"""Inert proof plans and revision-bound Lean references for notebook blocks."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from enum import StrEnum

from .limits import LIMITS
from .notebook_outline import block_metadata
from .notebook_project import NotebookProject
from .notebook_theory_source import TheoryError, locate, read_sources

__all__ = ("DeclarationRole", "handle", "validate_notes")

_FIELDS = ("scope", "quantifiers", "definitions", "sketch", "obligations")


class DeclarationRole(StrEnum):
    """What a linked Lean declaration is to its claim."""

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


def _link(project, reference):
    if not isinstance(reference, dict) or reference.get("role") not in tuple(DeclarationRole):
        raise TheoryError("unknown declaration role")
    declaration = _resolve(project, reference)
    if declaration.statement != reference.get(
        "statement"
    ) or declaration.source_digest != reference.get("source_digest"):
        raise TheoryError("Lean declaration changed before linking")
    link = {**asdict(declaration), "role": reference["role"]}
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
            if any(old[key] != new[key] for key in ("file", "name", "role")):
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
