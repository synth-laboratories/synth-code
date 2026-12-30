"""Reconcile existing notebook references and selected passages. See SUB-1953."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import astuple
from pathlib import Path
from typing import Any

from .limits_python import LIMITS as PY_LIMITS
from .notebook_evidence import (
    EVIDENCE_DIRECTORY,
    EvidenceError,
    EvidencePin,
    EvidenceStatus,
    EvidenceStore,
    _copied_digests,
    _latest_pins,
)
from .notebook_evidence_source import _FileState
from .notebook_links import NotebookLinks
from .notebook_outline import block_metadata
from .notebook_project import NotebookProject, ProjectError, ProjectSnapshot

__all__ = ("PARSE_SCHEMA", "cached_sources", "passage", "save_sources", "source_links")

PARSE_SCHEMA = """
CREATE TABLE IF NOT EXISTS neighborhood_parse (
    project TEXT NOT NULL, source TEXT NOT NULL, fingerprint TEXT NOT NULL,
    payload TEXT NOT NULL, PRIMARY KEY (project, source)
);
"""
Sources = dict[str, tuple[str, str]]


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def cached_sources(path: Path, project_id: str) -> Sources:
    if not path.exists():
        return {}
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=PY_LIMITS.graph_delta_lock_seconds)) as db:
            return {
                key: (fingerprint, payload)
                for key, fingerprint, payload in db.execute(
                    "SELECT source,fingerprint,payload FROM neighborhood_parse WHERE project=?", (project_id,)
                )
            }
    except sqlite3.DatabaseError:
        # An old, busy or truncated cache has no authority to suppress parsing.
        return {}


def save_sources(db: sqlite3.Connection, project_id: str, rows: Sources) -> None:
    prior = dict(db.execute("SELECT source,fingerprint FROM neighborhood_parse WHERE project=?", (project_id,)))
    db.executemany(
        "DELETE FROM neighborhood_parse WHERE project=? AND source=?",
        ((project_id, key) for key in prior.keys() - rows.keys()),
    )
    db.executemany(
        "INSERT OR REPLACE INTO neighborhood_parse VALUES(?,?,?,?)",
        (
            (project_id, key, checksum, payload)
            for key, (checksum, payload) in rows.items()
            if prior.get(key) != checksum
        ),
    )


def _dependencies(links: NotebookLinks, key: str, tokens: list, claims: dict[str, str]) -> str:
    # Missing targets matter too. A later import can resolve a previously literal token.
    values = []
    bindings = links._bindings(key)
    for kind, label, token in tokens:
        if kind != "page":
            values.append(claims.get(label) if label in links.blocks else None)
        elif token in bindings or "|" in label:
            binding = bindings.get(token)
            page = binding.get("target_id") if isinstance(binding, dict) else label.rsplit("|", 1)[-1]
            values.append(claims.get(page) if isinstance(page, str) and page in links.pages else None)
        else:
            values.append([(pid, claims[pid]) for pid in links._names.get(label.casefold(), [])])
    return digest(values)


def source_links(links: NotebookLinks, key: str, claims: dict[str, str], old: Sources, pending: Sources) -> dict:
    block = links.blocks[key]
    if not any(marker in block.text for marker in ("[[", "((", "#", "::")):
        return {}
    page_id = links.anchors[key].page_id
    fingerprint = digest([2, page_id, block.text, block.metadata, claims[key]])
    cache_key = "links/" + key
    if cache_key in old:
        checksum, payload = old[cache_key]
        if digest([fingerprint, payload]) == checksum:
            tokens, dependencies, facts = json.loads(payload)
            if dependencies == _dependencies(links, key, tokens, claims):
                pending[cache_key] = old[cache_key]
                return facts
    tokens = [(kind, label, block.text[start:end]) for start, end, kind, label in links._tokens(block.text)]
    facts = {}
    meta = block_metadata(block)
    for link in links._parse(key):
        target = link.target.target_id if link.target else None
        identity = digest([key, link.start, link.end, link.token])
        facts[identity] = {
            "kind": link.kind,
            "source": key,
            "target": target,
            "standing": link.state.value,
            "source_revision": claims[key],
            "target_revision": claims.get(target),
            "page_id": page_id,
            "author": meta.get("roam_author", meta.get("author")),
            "reason": link.excerpt,
            "selector": [link.start, link.end],
            "token": link.token,
            "inputs": [],
        }
    payload = json.dumps([tokens, _dependencies(links, key, tokens, claims), facts], sort_keys=True)
    pending[cache_key] = digest([fingerprint, payload]), payload
    return facts


def passage(project: NotebookProject, snapshot: ProjectSnapshot, pin: EvidencePin) -> dict:
    """Re-anchor only exact, unambiguous excerpts. Never change a pin's standing or saved bytes."""
    origin = {"block_id": pin.block_id, "revision": pin.project_revision, "start": pin.claim_start}
    review = {"anchor_state": "review_required", "anchor_history": [origin]}
    if pin.claim_start is None or not pin.claim:
        return {}
    try:
        before = project.revision(pin.project_revision)
    except ProjectError:
        return review
    original = next((b for page in before.pages for b in page.blocks if b.id == pin.block_id), None)
    page = next((p for p in snapshot.pages if any(b.id == pin.block_id for b in p.blocks)), None)
    if original is None or page is None:
        return review
    start = next(i for i, b in enumerate(page.blocks) if b.id == pin.block_id)
    block = page.blocks[start]
    if block.text == original.text:
        return {"anchor_state": "exact", "anchor_history": [origin]}
    # The right side of a split follows the original subtree. Do not search unrelated prose.
    candidates = [block]
    old_ids = {b.id for p in before.pages for b in p.blocks}
    for right in page.blocks[start + 1 :]:
        if right.id in old_ids:
            break
        candidates.append(right)
    matches = []
    for candidate in candidates:
        index = candidate.text.find(pin.claim)
        if index < 0:
            continue
        if candidate.text.find(pin.claim, index + 1) >= 0 or matches:
            return review
        matches.append((candidate, index))
    if not matches:
        return review
    candidate, index = matches[0]
    if (
        candidate.id != pin.block_id
        and "".join(b.text for b in candidates[: candidates.index(candidate) + 1]) != original.text
    ):
        return review
    current = {"block_id": candidate.id, "start": index, "revision": snapshot.revision}
    return {"anchor_state": "reanchored", "anchor_history": [origin, current]}


def source_state(store: EvidenceStore, path: str) -> tuple | None:
    """Use the evidence reader's regular-file, private-path and symlink checks."""
    try:
        with store._sources._opened(path) as stream:
            return astuple(_FileState.of(stream))
    except EvidenceError:
        # A missing, unsafe or inaccessible source must have its standing recomputed.
        return None


def current_pins(
    store: EvidenceStore, snapshot: ProjectSnapshot, claims: dict, old: Sources, pending: Sources, states: dict
) -> list:
    pins = store.pins()
    latest = _latest_pins(pins)
    copied = _copied_digests(pins)
    result = []
    for pin in latest.values():
        if pin.withdrawn:
            continue
        dependencies = []
        for path in (pin.source_path, *(name for name, _ in pin.inputs)):
            if path not in states:
                states[path] = source_state(store, path)
            dependencies.append(states[path])
        identities = [claims.get(key) for key, _ in pin.block_digests]
        signature = [pin.project_id, pin.revision, identities, dependencies, pin.source_digest in copied]
        key = "pin/" + pin.revision
        prior = old.get(key)
        if prior and prior[0] == digest([signature, prior[1]]) and None not in dependencies:
            status = EvidenceStatus(prior[1])
        else:
            status = store._status(pin, latest, copied, snapshot, reads_large=False)
        if (
            status in {EvidenceStatus.CURRENT, EvidenceStatus.STALE, EvidenceStatus.UNPINNED}
            and None not in dependencies
        ):
            pending[key] = (digest([signature, status.value]), status.value)
        result.append((pin, status))
    return result


def watermark(project: NotebookProject, owner: Path) -> tuple:
    """Reject a delayed projection even when only proof or review records changed."""
    result = []
    for path in (
        project.notebook_root / EVIDENCE_DIRECTORY / "revisions.json",
        project._directory / "graph.json",
        owner / "keep-question-records.json",
    ):
        try:
            info = path.lstat()
        except FileNotFoundError:
            result.append(None)
        else:
            result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(result)
