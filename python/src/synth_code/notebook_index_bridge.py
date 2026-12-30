"""Accountless-safe local Notebook to Synth Index query & citation pin bridge (SUB-962).

Extracts ONLY explicitly selected notebook blocks under strict byte bounds (refusing
whole-notebook uploads fail-closed), pins authorized Index citations into the local
notebook's private evidence ledger without mutating researcher prose, and performs
zero ambient network traffic when offline or unconfigured.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import unquote, urlsplit

from .limits import LIMITS
from .notebook_authorship import without_authors
from .notebook_bridge_security import (
    _is_non_public_ip,
    contains_host_home_path,
    map_index_audience_to_v2,
)
from .notebook_index_custody import PinAccess, PinCustody, PinRetention
from .notebook_index_parts import (
    IndexBridgeError,
    IndexBridgeRefusalCode,
    NotePart,
    is_whole,
    part_text,
    redacted,
    selected_parts,
)
from .notebook_lock import let_go
from .notebook_project import (
    Block,
    NotebookProject,
    ProjectError,
    ProjectErrorCode,
    _open_root,
    _read,
    _write,
    new_id,
)

__all__ = [
    "DEFAULT_MAX_SELECTION_BYTES",
    "DEFAULT_QUERY_LIMIT",
    "INDEX_CITATION_SCHEMA",
    "MAX_EXCERPT_BYTES",
    "MAX_PINNED_CITATIONS",
    "MAX_SELECTION_BLOCKS",
    "MAX_SELECTION_BYTES",
    "SCOPED_QUERY_SCHEMA",
    "IndexAudienceScope",
    "IndexBridgeError",
    "IndexBridgeRefusalCode",
    "PinnedIndexCitation",
    "ScopedIndexQuery",
    "build_scoped_index_query",
    "list_pinned_index_citations",
    "pin_index_citation_to_notebook",
    "update_pin_custody",
]

SCOPED_QUERY_SCHEMA = "synth.notebook-index-query.v1"
INDEX_CITATION_SCHEMA = "synth.notebook-index-citations.v1"
_EVIDENCE_DIR = ".synth-evidence"
_CITATIONS_LEDGER = "index-citations.json"

DEFAULT_MAX_SELECTION_BYTES = LIMITS.notebook_index_bridge_default_max_selection_bytes
MAX_SELECTION_BYTES = LIMITS.notebook_index_bridge_max_selection_bytes
MAX_SELECTION_BLOCKS = LIMITS.notebook_index_bridge_max_selection_blocks
DEFAULT_QUERY_LIMIT = LIMITS.notebook_index_bridge_default_query_limit
MAX_QUERY_LIMIT = LIMITS.notebook_index_bridge_max_query_limit
MAX_COLLECTIONS = LIMITS.notebook_index_bridge_max_collections
MAX_EXCERPT_BYTES = LIMITS.notebook_index_bridge_max_excerpt_bytes
MAX_TITLE_BYTES = LIMITS.notebook_index_bridge_max_title_bytes
MAX_URI_BYTES = LIMITS.notebook_index_bridge_max_uri_bytes
MAX_PINNED_CITATIONS = LIMITS.notebook_index_bridge_max_pinned_citations

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z")
_SYNTH_URI_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_ALLOWED_PIN_SCHEMES = frozenset({"https", "synth-index"})


class IndexAudienceScope(StrEnum):
    """Explicit audience scope for Notebook -> Index lookups and pinned citations (v1 + v2)."""

    PUBLIC = "public"
    PRIVATE = "private"
    PRIVATE_ORG = "private_org"
    PUBLIC_REVIEWED = "public_reviewed"
    PRIVATE_LAB = "private_lab"
    CUSTOMER_SCOPED = "customer_scoped"
    INTERNAL_RESEARCH = "internal_research"

    def to_v2_audience(self) -> str:
        return map_index_audience_to_v2(self.value)


@dataclass(frozen=True, slots=True)
class SelectedBlockExcerpt:
    """Bounded excerpt extracted from one explicitly selected notebook block."""

    block_id: str
    page_id: str
    text: str
    byte_length: int
    block_digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "page_id": self.page_id,
            "text": self.text,
            "byte_length": self.byte_length,
            "block_digest_sha256": self.block_digest_sha256,
        }


@dataclass(frozen=True, slots=True)
class ScopedIndexQuery:
    """Bounded, selection-only query payload safe for scoped Synth Index submission."""

    schema: str
    project_id: str
    project_revision: str
    audience_scope: IndexAudienceScope
    selection_block_ids: tuple[str, ...]
    selected_blocks: tuple[SelectedBlockExcerpt, ...]
    query_text: str
    selection_bytes: int
    max_selection_bytes: int
    selection_digest_sha256: str
    collections: tuple[str, ...]
    limit: int
    notebook_uploaded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "project_id": self.project_id,
            "project_revision": self.project_revision,
            "audience_scope": self.audience_scope.value,
            "selection_block_ids": list(self.selection_block_ids),
            "selected_blocks": [item.to_dict() for item in self.selected_blocks],
            "query_text": self.query_text,
            "selection_bytes": self.selection_bytes,
            "max_selection_bytes": self.max_selection_bytes,
            "selection_digest_sha256": self.selection_digest_sha256,
            "collections": list(self.collections),
            "limit": self.limit,
            "notebook_uploaded": self.notebook_uploaded,
        }


@dataclass(frozen=True, slots=True)
class PinnedIndexCitation:
    """A Synth Index citation as saved in the notebook's private evidence store.

    This is the stored record. Show, quote or export it only through ``notebook_index_pins``.
    """

    pin_id: str
    project_id: str
    project_revision: str
    anchor_block_id: str | None
    anchor_block_digest_sha256: str | None
    contribution_id: str
    revision_id: str
    revision_digest_sha256: str
    audience_scope: IndexAudienceScope
    asset_id: str | None
    title: str
    excerpt: str
    clickable_uri: str | None
    pinned_at: str
    pin_digest_sha256: str
    custody: PinCustody = field(default_factory=PinCustody)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pin_id": self.pin_id, "project_id": self.project_id,
            "project_revision": self.project_revision, "anchor_block_id": self.anchor_block_id,
            "anchor_block_digest_sha256": self.anchor_block_digest_sha256,
            "contribution_id": self.contribution_id, "revision_id": self.revision_id,
            "revision_digest_sha256": self.revision_digest_sha256,
            "audience_scope": self.audience_scope.value, "asset_id": self.asset_id,
            "title": self.title, "excerpt": self.excerpt, "clickable_uri": self.clickable_uri,
            "pinned_at": self.pinned_at, "pin_digest_sha256": self.pin_digest_sha256,
            "custody": self.custody.to_dict(),
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _block_digest(block: Block) -> str:
    canonical = json.dumps(
        {
            "id": block.id,
            "text": block.text,
            "references": list(block.references),
            "metadata": without_authors(block).metadata,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return _sha256_bytes(canonical)


def _contains_host_home_path(value: str) -> bool:
    return contains_host_home_path(value)


def _reject_host_home_path(field: str, value: str) -> None:
    if contains_host_home_path(value):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.HOST_PATH_REFUSED,
            f"{field} contains a local host user path and cannot be exported or pinned",
        )


def _coerce_audience(audience_scope: str | IndexAudienceScope) -> IndexAudienceScope:
    if isinstance(audience_scope, IndexAudienceScope):
        return audience_scope
    if not isinstance(audience_scope, str):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.AUDIENCE_INVALID,
            "audience_scope must be 'public', 'private', or 'private_org'",
        )
    try:
        return IndexAudienceScope(audience_scope.strip().lower())
    except ValueError as exc:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.AUDIENCE_INVALID,
            f"unsupported audience_scope: {audience_scope!r}",
        ) from exc


def build_scoped_index_query(
    project: NotebookProject,
    selection: Sequence[str | NotePart],
    audience_scope: str | IndexAudienceScope,
    max_selection_bytes: int = DEFAULT_MAX_SELECTION_BYTES,
    *,
    collections: Sequence[str] = (),
    limit: int = DEFAULT_QUERY_LIMIT,
    endpoint_configured: bool = True,
    offline: bool = False,
) -> ScopedIndexQuery:
    """Build a strictly bounded query from ONLY the selected blocks, or the chosen part of each.

    Hard-refuses whole-notebook uploads (`index_bridge_whole_notebook_refused`) and
    offline/unconfigured remote lookups (`index_bridge_offline_refused`) with zero
    ambient network traffic.
    """
    if offline or not endpoint_configured:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.OFFLINE_REFUSED,
            "Scoped Index query requires an online, configured Index endpoint",
        )
    scope = _coerce_audience(audience_scope)
    if type(max_selection_bytes) is not int or not (1 <= max_selection_bytes <= MAX_SELECTION_BYTES):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED,
            f"max_selection_bytes must be an integer in 1..{MAX_SELECTION_BYTES}",
        )
    parts = selected_parts(selection)
    ordered_ids = [part.block_id for part in parts]
    if len(ordered_ids) > MAX_SELECTION_BLOCKS:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED,
            f"Selection exceeds maximum of {MAX_SELECTION_BLOCKS} blocks",
        )

    snapshot = project.read()
    blocks_by_id: dict[str, tuple[str, Block]] = {}
    for page in snapshot.pages:
        for block in page.blocks:
            blocks_by_id[block.id] = (page.id, block)

    total_blocks = len(blocks_by_id)
    if total_blocks == 0:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.BLOCK_NOT_FOUND,
            "Notebook contains no blocks to select",
        )
    non_empty_ids = {bid for bid, (_, blk) in blocks_by_id.items() if blk.text.strip()}
    selected_set = {
        part.block_id for part in parts
        if part.block_id in blocks_by_id and is_whole(blocks_by_id[part.block_id][1].text, part)
    }
    if (total_blocks > 1 and selected_set == set(blocks_by_id)) or (
        len(non_empty_ids) > 1 and non_empty_ids.issubset(selected_set)
    ):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED,
            "Selecting every non-empty block in a multi-block notebook is refused; narrow selection",
        )

    excerpts: list[SelectedBlockExcerpt] = []
    text_parts: list[str] = []
    total_bytes = 0
    for block_id, part in zip(ordered_ids, parts, strict=True):
        found = blocks_by_id.get(block_id)
        if found is None:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.BLOCK_NOT_FOUND,
                f"Selected block {block_id!r} does not exist in notebook project",
            )
        page_id, block = found
        cleaned_text = part_text(block.text, part)
        if not cleaned_text:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.BLOCK_NOT_FOUND,
                f"Selected block {block_id!r} has no queryable text",
            )
        _reject_host_home_path(f"block:{block_id}", cleaned_text)
        part_bytes = len(cleaned_text.encode("utf-8"))
        total_bytes += part_bytes
        if total_bytes > max_selection_bytes:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED,
                f"Selected text exceeds max_selection_bytes ({max_selection_bytes})",
            )
        excerpts.append(
            SelectedBlockExcerpt(
                block_id=block.id,
                page_id=page_id,
                text=cleaned_text,
                byte_length=part_bytes,
                block_digest_sha256=_block_digest(block),
            )
        )
        text_parts.append(cleaned_text)

    norm_collections: list[str] = []
    for item in collections:
        col = str(item).strip()
        if col:
            if not _SAFE_ID_RE.fullmatch(col):
                raise IndexBridgeError(
                    IndexBridgeRefusalCode.AUDIENCE_INVALID,
                    f"Invalid collection identifier: {col!r}",
                )
            if col not in norm_collections:
                norm_collections.append(col)
    if len(norm_collections) > MAX_COLLECTIONS:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.AUDIENCE_INVALID,
            f"Collections exceed maximum of {MAX_COLLECTIONS}",
        )

    query_text = "\n\n".join(text_parts)
    bounded_limit = max(1, min(int(limit), MAX_QUERY_LIMIT))
    digest_payload = json.dumps(
        {
            "project_id": snapshot.project_id,
            "project_revision": snapshot.revision,
            "audience_scope": scope.value,
            "selection_block_ids": ordered_ids,
            "query_text": query_text,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")

    return ScopedIndexQuery(
        schema=SCOPED_QUERY_SCHEMA,
        project_id=snapshot.project_id,
        project_revision=snapshot.revision,
        audience_scope=scope,
        selection_block_ids=tuple(ordered_ids),
        selected_blocks=tuple(excerpts),
        query_text=query_text,
        selection_bytes=total_bytes,
        max_selection_bytes=max_selection_bytes,
        selection_digest_sha256=_sha256_bytes(digest_payload),
        collections=tuple(norm_collections),
        limit=bounded_limit,
        notebook_uploaded=False,
    )


def _validate_citation_uri(uri: str | None) -> str | None:
    if uri is None:
        return None
    raw = str(uri)
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned.encode("utf-8")) > MAX_URI_BYTES or any(
        ch in raw for ch in ("\r", "\n", "\x00", "\t", " ", "\\")
    ):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            f"Pinned citation URI invalid or exceeds {MAX_URI_BYTES} UTF-8 bytes",
        )
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_PIN_SCHEMES:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            f"Pinned citation URI scheme {scheme or '<empty>'!r} is not allowed; use https or synth-index",
        )
    _reject_host_home_path("clickable_uri", cleaned)
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            "Pinned citation URI must not contain embedded credentials",
        )
    decoded_path = unquote(parts.path)
    if ".." in parts.path or ".." in decoded_path or "\\" in decoded_path:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            "Pinned citation URI must not contain path traversal segments",
        )
    if scheme == "https":
        host = (parts.hostname or "").lower()
        try:
            _ = parts.port
        except ValueError as exc:
            raise IndexBridgeError(IndexBridgeRefusalCode.CITATION_INVALID, "invalid URI port") from exc
        if not host or ".." in host or not _HOST_RE.fullmatch(host) or _is_non_public_ip(host):
            raise IndexBridgeError(
                IndexBridgeRefusalCode.CITATION_INVALID,
                "Pinned https citation URI requires a valid public hostname",
            )
    else:
        if (
            not _SYNTH_URI_SEG_RE.fullmatch(parts.netloc)
            or not parts.path.startswith("/")
            or len(parts.path) <= 1
            or "//" in parts.path
        ):
            raise IndexBridgeError(
                IndexBridgeRefusalCode.CITATION_INVALID,
                "Pinned synth-index URI must use synth-index://<collection>/<id>",
            )
    return cleaned


@contextmanager
def _evidence_dir(project: NotebookProject, *, write: bool) -> Iterator[int | None]:
    with _open_root(project.notebook_root) as root:
        if write:
            try:
                os.mkdir(_EVIDENCE_DIR, mode=0o700, dir_fd=root)
            except FileExistsError:
                if not stat.S_ISDIR(
                    os.stat(_EVIDENCE_DIR, dir_fd=root, follow_symlinks=False).st_mode
                ):
                    raise IndexBridgeError(
                        IndexBridgeRefusalCode.STORAGE_ERROR,
                        "notebook evidence directory is unsafe",
                    ) from None
        try:
            directory = os.open(
                _EVIDENCE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root
            )
        except FileNotFoundError:
            if write:
                raise IndexBridgeError(
                    IndexBridgeRefusalCode.STORAGE_ERROR,
                    "notebook evidence directory unavailable",
                ) from None
            yield None
            return
        except OSError as exc:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.STORAGE_ERROR,
                "notebook evidence directory open failed",
            ) from exc
        try:
            meta = os.fstat(directory)
            if meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                raise IndexBridgeError(
                    IndexBridgeRefusalCode.STORAGE_ERROR,
                    "notebook evidence directory must be private (0700)",
                )
            if write:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield directory
        except OSError as exc:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.STORAGE_ERROR,
                "notebook evidence lock failed",
            ) from exc
        finally:
            let_go(directory)


def _load_pins(directory: int, project_id: str) -> list[dict[str, Any]]:
    try:
        raw = _read(directory, _CITATIONS_LEDGER)
    except ProjectError as exc:
        if exc.code == ProjectErrorCode.MISSING:
            return []
        raise IndexBridgeError(
            IndexBridgeRefusalCode.STORAGE_ERROR,
            "pinned index citations ledger unreadable",
        ) from exc
    try:
        parsed = json.loads(raw)
        if parsed.get("schema") != INDEX_CITATION_SCHEMA or parsed.get("project_id") != project_id:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.STORAGE_ERROR,
                "pinned index citations ledger schema or project mismatch",
            )
        entries = parsed.get("citations")
        if not isinstance(entries, list) or len(entries) > MAX_PINNED_CITATIONS:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.STORAGE_ERROR,
                "pinned index citations ledger invalid",
            )
        return entries
    except (ValueError, KeyError, TypeError) as exc:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.STORAGE_ERROR,
            "pinned index citations ledger corrupt",
        ) from exc


def _save_pins(directory: int, project_id: str, entries: list[dict[str, Any]]) -> None:
    ledger = {"schema": INDEX_CITATION_SCHEMA, "project_id": project_id, "citations": entries}
    raw = json.dumps(ledger, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    _write(directory, _CITATIONS_LEDGER, raw)


def update_pin_custody(
    project: NotebookProject, change: Callable[[PinnedIndexCitation], PinCustody]
) -> int:
    """Replace the custody of each pin with what ``change`` returns. Saved text is never touched."""
    snapshot = project.read()
    with _evidence_dir(project, write=False) as existing:
        if existing is None:
            return 0
    with _evidence_dir(project, write=True) as directory:
        assert directory is not None
        entries = _load_pins(directory, snapshot.project_id)
        changed = 0
        for entry in entries:
            pin = _pin_from_entry(entry)
            custody = change(pin)
            if custody != pin.custody:
                entry["custody"] = custody.to_dict()
                changed += 1
        if changed:
            _save_pins(directory, snapshot.project_id, entries)
    return changed


def pin_index_citation_to_notebook(
    project: NotebookProject,
    citation_payload: Mapping[str, Any],
    *,
    anchor_block_id: str | None = None,
    account: str | None = None,
) -> PinnedIndexCitation:
    """Pin an authorized Synth Index citation into the local notebook's private evidence store.

    Enforces immutable ``(contribution_id, revision_id, revision_digest_sha256, audience_scope)``
    provenance, blocks local host-home path leaks, and never mutates researcher prose.

    ``account`` is the signed-in account that read the source, never a value from the payload.
    The title and excerpt are saved only for a known account and with ``local_retention: permitted``.
    """
    if not isinstance(citation_payload, Mapping):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            "citation_payload must be a mapping",
        )
    contribution_id = str(
        citation_payload.get("contribution_id") or citation_payload.get("source_id") or ""
    ).strip()
    revision_id = str(citation_payload.get("revision_id") or "").strip()
    revision_digest = str(
        citation_payload.get("revision_digest_sha256")
        or citation_payload.get("content_sha256")
        or ""
    ).strip()
    if not _SAFE_ID_RE.fullmatch(contribution_id):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            "contribution_id is required and must be a safe identifier",
        )
    if not _SAFE_ID_RE.fullmatch(revision_id):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            "revision_id is required and must be a safe identifier",
        )
    if not _SHA256_RE.fullmatch(revision_digest):
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            "revision_digest_sha256 must be a canonical lowercase 64-hex SHA-256 digest",
        )
    raw_audience = citation_payload.get("audience_scope")
    if raw_audience is None:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.AUDIENCE_INVALID,
            "audience_scope is required on pinned Index citations",
        )
    audience = _coerce_audience(str(raw_audience))

    raw_asset = citation_payload.get("asset_id") or citation_payload.get("section_anchor")
    asset_id = None if raw_asset is None else str(raw_asset).strip() or None
    if asset_id is not None:
        _reject_host_home_path("asset_id", asset_id)
        if ".." in asset_id or len(asset_id) > 128:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.CITATION_INVALID,
                "asset_id contains disallowed traversal or exceeds 128 bytes",
            )

    title = redacted(str(citation_payload.get("title") or contribution_id).strip())
    excerpt = redacted(str(citation_payload.get("excerpt") or citation_payload.get("snippet") or "").strip())
    _reject_host_home_path("title", title)
    _reject_host_home_path("excerpt", excerpt)
    if len(title.encode("utf-8")) > MAX_TITLE_BYTES:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            f"Citation title exceeds {MAX_TITLE_BYTES} UTF-8 bytes",
        )
    if len(excerpt.encode("utf-8")) > MAX_EXCERPT_BYTES:
        raise IndexBridgeError(
            IndexBridgeRefusalCode.CITATION_INVALID,
            f"Citation excerpt exceeds {MAX_EXCERPT_BYTES} UTF-8 bytes",
        )
    permitted = account is not None and citation_payload.get("local_retention") == PinRetention.PERMITTED
    if not permitted:
        title, excerpt = contribution_id, ""
    clickable_uri = _validate_citation_uri(
        citation_payload.get("clickable_uri") or citation_payload.get("uri")
    )

    snapshot = project.read()
    anchor_digest: str | None = None
    cleaned_anchor = None if anchor_block_id is None else anchor_block_id.strip() or None
    if cleaned_anchor is not None:
        blocks = {b.id: b for page in snapshot.pages for b in page.blocks}
        if cleaned_anchor not in blocks:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.BLOCK_NOT_FOUND,
                f"Anchor block {cleaned_anchor!r} does not exist in notebook",
            )
        anchor_digest = _block_digest(blocks[cleaned_anchor])

    pin_id = f"idxpin-{new_id()}"
    pinned_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    provenance_bytes = json.dumps(
        {
            "project_id": snapshot.project_id,
            "project_revision": snapshot.revision,
            "anchor_block_id": cleaned_anchor,
            "contribution_id": contribution_id,
            "revision_id": revision_id,
            "revision_digest_sha256": revision_digest,
            "audience_scope": audience.value,
            "asset_id": asset_id,
            "excerpt": excerpt,
            "clickable_uri": clickable_uri,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    pin = PinnedIndexCitation(
        pin_id=pin_id,
        project_id=snapshot.project_id,
        project_revision=snapshot.revision,
        anchor_block_id=cleaned_anchor,
        anchor_block_digest_sha256=anchor_digest,
        contribution_id=contribution_id,
        revision_id=revision_id,
        revision_digest_sha256=revision_digest,
        audience_scope=audience,
        asset_id=asset_id,
        title=title or contribution_id,
        excerpt=excerpt,
        clickable_uri=clickable_uri,
        pinned_at=pinned_at,
        pin_digest_sha256=_sha256_bytes(provenance_bytes),
        custody=PinCustody(
            account=account,
            access=PinAccess.UNCONFIRMED if account is None else PinAccess.CONFIRMED,
            retention=PinRetention.PERMITTED if permitted else PinRetention.NOT_PERMITTED,
        ),
    )

    with _evidence_dir(project, write=True) as directory:
        assert directory is not None
        entries = _load_pins(directory, snapshot.project_id)
        if len(entries) >= MAX_PINNED_CITATIONS:
            raise IndexBridgeError(
                IndexBridgeRefusalCode.STORAGE_ERROR,
                "pinned index citation limit reached",
            )
        entries.append(pin.to_dict())
        _save_pins(directory, snapshot.project_id, entries)

    return pin


def list_pinned_index_citations(project: NotebookProject) -> tuple[PinnedIndexCitation, ...]:
    """The stored records. A screen, an agent or an export reads ``notebook_index_pins`` instead."""
    snapshot = project.read()
    with _evidence_dir(project, write=False) as directory:
        if directory is None:
            return ()
        entries = _load_pins(directory, snapshot.project_id)
    return tuple(_pin_from_entry(item) for item in entries)


def _pin_from_entry(item: Mapping[str, Any]) -> PinnedIndexCitation:
    """Read one saved pin. The file may have been edited, so it meets the same patterns as a new pin."""
    try:
        custody = PinCustody.from_entry(item)
        pin = PinnedIndexCitation(
            pin_id=str(item["pin_id"]),
            project_id=str(item["project_id"]),
            project_revision=str(item["project_revision"]),
            anchor_block_id=item.get("anchor_block_id"),
            anchor_block_digest_sha256=item.get("anchor_block_digest_sha256"),
            contribution_id=str(item["contribution_id"]),
            revision_id=str(item["revision_id"]),
            revision_digest_sha256=str(item["revision_digest_sha256"]),
            audience_scope=_coerce_audience(str(item["audience_scope"])),
            asset_id=item.get("asset_id"),
            title=str(item["title"]),
            excerpt=str(item["excerpt"]),
            clickable_uri=_validate_citation_uri(item.get("clickable_uri")),
            pinned_at=str(item["pinned_at"]),
            pin_digest_sha256=str(item["pin_digest_sha256"]),
            custody=custody,
        )
    except (KeyError, ValueError) as exc:
        cause = str(exc) if isinstance(exc, ValueError) else "a pinned index citation lacks a field"
        raise IndexBridgeError(IndexBridgeRefusalCode.STORAGE_ERROR, cause) from exc
    ids = (pin.pin_id, pin.contribution_id, pin.revision_id)
    digests = (pin.revision_digest_sha256, pin.pin_digest_sha256)
    note = "" if pin.anchor_block_id is None else pin.anchor_block_id
    if (
        not all(_SAFE_ID_RE.fullmatch(value) for value in ids)
        or not all(_SHA256_RE.fullmatch(value) for value in digests)
        or not isinstance(note, str)
        or not note.isprintable()
    ):
        raise IndexBridgeError(IndexBridgeRefusalCode.STORAGE_ERROR, "a pinned index citation has an invalid id or digest")
    return pin
