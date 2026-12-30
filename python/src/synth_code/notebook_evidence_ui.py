"""Owner-reviewed evidence presentation and revision-bound promotion for SUB-871."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path

from .notebook_evidence import (
    EvidenceError,
    EvidencePin,
    EvidenceRelation,
    EvidenceStore,
    _display_pin,
    _now,
    selected_claim,
)
from .notebook_evidence_source import SourceFile
from .notebook_links import NotebookLinks
from .notebook_project import Block, NotebookProject, ProjectError

__all__ = ["evidence_rows", "handle", "handoff_selection"]

_FIELDS = {
    "block_id",
    "claim_selection",
    "project_revision",
    "source_path",
    "locator",
    "author",
    "method",
    "outcome",
    "kind",
    "relation",
    "inputs",
    "run_id",
    "trial_id",
    "empirical_grade",
    "affected_blocks",
    "evidence_id",
    "expected_revision",
}


class EvidenceUIError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def _text(params, key, *, required=True, maximum=8192):
    value = params.get(key, "")
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise EvidenceUIError("invalid_" + key)
    return value


def _source_view(source: SourceFile) -> dict:
    try:
        text = None if source.data is None else source.data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    return {
        "digest": source.digest,
        "bytes": source.size,
        "text": text,
        "binary": source.data is not None and text is None,
        "copied": source.data is not None,
    }


def _retained_view(store: EvidenceStore, pin: EvidencePin) -> dict:
    data = store.reopen(pin.revision)
    if data is None:
        assert pin.reference_bytes is not None  # The ledger refuses to load any other pair.
        return _source_view(SourceFile(pin.source_digest, pin.reference_bytes, None))
    return _source_view(SourceFile(pin.source_digest, len(data), data))


def evidence_rows(project: NotebookProject) -> list[dict]:
    return [
        {**asdict(pin), "status": status.value} for pin, status in EvidenceStore(project).statuses()
    ]


def _row(store: EvidenceStore, pin: EvidencePin) -> dict:
    return {**asdict(pin), "status": store.status(pin).value, "comparison_decision": pin.comparison_decision}


def _pin(store, revision):
    for pin in store.pins():
        if pin.revision == revision:
            return pin
    raise EvidenceUIError("missing_evidence")


def _block(snapshot, block_id):
    index = NotebookLinks(snapshot)
    anchor = index.locate(block_id)
    item = index.resolve(anchor) if anchor is not None else None
    if not isinstance(item, Block):
        raise EvidenceUIError("missing_block")
    return {"anchor": asdict(anchor), "text": item.text, "references": list(item.references)}


def _preview(project, store, params):
    if params.keys() - _FIELDS:
        raise EvidenceUIError("invalid_preview_fields")
    current = project.read()
    revision = _text(params, "project_revision")
    if revision != current.revision:
        raise EvidenceUIError("stale_project_revision")
    candidate = {
        key: _text(params, key)
        for key in (
            "block_id",
            "project_revision",
            "source_path",
            "locator",
            "author",
            "method",
            "outcome",
        )
    }
    candidate.update(
        {
            "kind": params.get("kind", "informal"),
            "relation": params.get("relation", "supporting"),
            **{
                key: _text(params, key, required=False)
                for key in ("run_id", "trial_id", "empirical_grade")
            },
        }
    )
    if candidate["kind"] not in ("informal", "experiment", "formal"):
        raise EvidenceUIError("invalid_kind")
    if candidate["relation"] not in tuple(EvidenceRelation) or candidate["relation"] == EvidenceRelation.NEEDS_REVIEW:
        raise EvidenceUIError("invalid_relation")
    for key in ("inputs", "affected_blocks"):
        items = params.get(key, [])
        if (
            not isinstance(items, list)
            or len(items) > 64
            or any(not isinstance(item, str) or not item or len(item) > 1024 for item in items)
            or len(set(items)) != len(items)
        ):
            raise EvidenceUIError("invalid_" + key)
        candidate[key] = items
    for key in ("evidence_id", "expected_revision"):
        if key in params:
            candidate[key] = _text(params, key)
    if bool(candidate.get("evidence_id")) != bool(candidate.get("expected_revision")):
        raise EvidenceUIError("invalid_base_evidence")
    if candidate.get("expected_revision"):
        prior = _pin(store, candidate["expected_revision"])
        if prior.evidence_id != candidate["evidence_id"] or prior.withdrawn:
            raise EvidenceUIError("stale_evidence_revision")
        latest = next(pin for pin in reversed(store.pins()) if pin.evidence_id == prior.evidence_id)
        if latest.revision != prior.revision:
            raise EvidenceUIError("stale_evidence_revision")
    block = _block(current, candidate["block_id"])
    selection = params.get("claim_selection")
    claim, start = selected_claim(block["text"], selection)
    if start is not None:
        candidate["claim_selection"] = selection
    for block_id in candidate["affected_blocks"]:
        _block(current, block_id)
    source = _source_view(store.measure(candidate["source_path"]))
    inputs = [[path, store.measure(path).digest] for path in candidate["inputs"]]
    if project.read() != current:
        raise EvidenceUIError("stale_project_revision")
    authorization = {
        "project_id": current.project_id,
        "candidate": candidate,
        "source_digest": source["digest"],
        "input_digests": inputs,
    }
    return {
        **authorization,
        "block": block,
        "claim": claim,
        "source": source,
        "preview_digest": _digest(_json(authorization)),
        "requires_confirmation": True,
    }


def _confirm_preview(project, store, params):
    saved = params.get("preview")
    if not isinstance(saved, dict) or not isinstance(saved.get("candidate"), dict):
        raise EvidenceUIError("missing_preview")
    checked = _preview(project, store, saved["candidate"])
    if saved.get("preview_digest") != checked["preview_digest"]:
        raise EvidenceUIError("stale_evidence_preview")
    candidate = dict(checked["candidate"])
    candidate["expected_project_revision"] = candidate.pop("project_revision")
    candidate["expected_source_digest"] = checked["source_digest"]
    candidate["expected_inputs"] = [tuple(item) for item in checked["input_digests"]]
    return {"pin": _row(store, store.promote(**candidate))}


def _inspect(project, store, pin):
    block = None
    try:
        original = project.revision(pin.project_revision)
        block = _block(original, pin.block_id)
        block["anchor"]["revision"] = original.revision
        block["page_title"] = next(page.title for page in original.pages if page.id == block["anchor"]["page_id"])
    except (ProjectError, EvidenceUIError):
        # The evidence claim is retained independently; never substitute a live block.
        block = {"text": pin.claim, "historical_block_unavailable": True}
    return {
        "pin": _row(store, pin),
        "source": _retained_view(store, pin),
        "block": block,
    }


def handoff_selection(project: NotebookProject, snapshot, context: dict) -> dict:
    """Quote the displayed claim and its standing. Never include source bytes or adjacent text."""
    store = EvidenceStore(project)
    filters = context.get("filters")
    if not isinstance(filters, dict) or context.get("revision") != snapshot.revision:
        raise EvidenceUIError("stale_selection")
    pin = _pin(store, _text(filters, "pin_revision"))
    inspected = _inspect(project, store, pin)
    status = inspected["pin"]["status"]
    expected = {"pin_revision": pin.revision, "source_digest": pin.source_digest, "status": status}
    if (
        filters != expected or status == "withdrawn" or context.get("target_id") != pin.source_path
        or project.read().revision != snapshot.revision
    ):
        raise EvidenceUIError("stale_selection")
    page = inspected["block"].get("page_title") or "Original page unavailable"
    lines = [
        f"{pin.relation.replace('_', ' ').capitalize()} · {pin.kind.capitalize()} · {status.replace('_', ' ')} at quote",
        f"Page · {page}",
        f"Claim · {pin.claim}",
        f"Method · {pin.method}",
    ]
    if pin.comparison_decision:
        lines.append(f"Decision · {pin.decision}")
    # The inspector hides structured outcome payloads. They can include private raw traces.
    if pin.outcome and not pin.outcome.lstrip().startswith(("{", "[")):
        lines.append(f"Outcome · {pin.outcome}")
    lines.extend([f"Location · {pin.locator}", f"Source SHA-256 · {pin.source_digest}", f"Pin · {pin.revision}"])
    return {
        "kind": "evidence", "target_id": pin.source_path, "revision": snapshot.revision,
        "filters": expected, "excerpt": "\n".join(lines),
    }


def _compare(project, store, pin):
    historical = _inspect(project, store, pin)
    try:
        source = _source_view(store.measure(pin.source_path))
    except EvidenceError:
        source = {"missing": True}
    try:
        block = _block(project.read(), pin.block_id)
    except EvidenceUIError:
        block = {"missing": True}
    return {"historical": historical, "current": {"source": source, "block": block}}


def _review(store, params):
    revision = _text(params, "revision")
    review = _text(params, "review")
    decision = _text(params, "decision", required=False)
    with store._directory(write=True) as directory:
        revisions = store._load(directory)
        original = next((item for item in revisions if item.pin.revision == revision), None)
        if original is None or original.pin.withdrawn:
            raise EvidenceUIError("missing_evidence")
        latest = store._latest(revisions, original.pin.evidence_id)
        if latest is None or latest.pin.revision != revision:
            raise EvidenceUIError("stale_evidence_revision")
        if _display_pin(original.pin).relation == EvidenceRelation.NEEDS_REVIEW:
            raise EvidenceUIError("conflicting_comparison_requires_revision")
        if original.pin.comparison_decision:
            if decision and decision != original.pin.decision:
                raise EvidenceUIError("comparison_decision_is_fixed")
            decision = original.pin.decision
        pin = replace(
            original.pin,
            parent_revision=revision,
            review=review,
            decision=decision,
            created_at=_now(),
        )
        reviewed = store._append(directory, revisions, pin, original.source)
    return {"pin": _row(store, _display_pin(reviewed))}


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Read and mutate evidence only through the trusted local owner bridge."""
    if action in {"inspect_package", "verify_portable"}:
        from .notebook_package_inspect import inspect_portable_package

        return inspect_portable_package(project, owner, params)
    del owner
    store = EvidenceStore(project)
    if params.get("project_id", store.project_id) != store.project_id:
        raise EvidenceUIError("wrong_project")
    if action in {"list", "history"}:
        pins = evidence_rows(project)
        if action == "history":
            identifier = _text(params, "evidence_id")
            pins = [pin for pin in pins if pin["evidence_id"] == identifier]
        return {"pins": pins}
    if action == "preview":
        return _preview(project, store, params)
    if action == "pin":
        return _confirm_preview(project, store, params)
    if action == "review":
        return _review(store, params)
    if action in {"inspect", "compare", "status", "withdraw"}:
        pin = _pin(store, _text(params, "revision"))
        if action == "inspect":
            return _inspect(project, store, pin)
        if action == "compare":
            return _compare(project, store, pin)
        if action == "status":
            return {"pin": _row(store, pin)}
        result = store.withdraw(pin.evidence_id, pin.revision)
        return {"pin": _row(store, result)}
    raise EvidenceUIError("unknown_action")
