"""Revision-fenced local Roam graph import (SUB-870)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .notebook_authorship import AUTHORSHIP_KEY
from .notebook_history import (
    history_diff,
    history_list,
    roam_import_preview,
)
from .notebook_limited import cut_text
from .notebook_line_marks import line_task
from .notebook_links import LinkState, NotebookLinks
from .notebook_lock import let_go
from .notebook_page_blocks import code_spans, in_fence
from .notebook_page_restore import restore_page, restore_preview
from .notebook_project import Block, NotebookProject, Page, ProjectSnapshot, new_id
from .notebook_workspace import source_project

__all__ = ["RoamError", "handle"]

_MAX_SOURCE_BYTES = LIMITS.notebook_roam_max_source_bytes
_MAX_PAGES = LIMITS.notebook_roam_max_pages
_MAX_BLOCKS = LIMITS.notebook_roam_max_blocks
_MAX_DEPTH = LIMITS.notebook_roam_max_depth
_MAX_TEXT = LIMITS.notebook_roam_max_text
_MAX_REPORT = LIMITS.notebook_roam_max_report
_UID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_TOKEN = re.compile(
    r"\{\{\[\[embed\]\]:\s*\(\(([^()\n]+)\)\)\s*\}\}|(\{\{[^}\n]*\}\})|\(\(([^()\n]+)\)\)"
)
_EMBED_BLOCK = re.compile(r"\{\{\[\[embed\]\]:\s*\(\([A-Za-z0-9_-]{1,100}\)\)\s*\}\}")
_MACRO = re.compile(r"\{\{[^}\n]*\}\}")
_MEDIA = re.compile(
    r"!\[[^\]\n]*\]\([^()\n]*\)|https?://[^\s]+\.(?:png|jpg|jpeg|gif|pdf|mp4)(?:\?[^\s]*)?",
    re.IGNORECASE,
)
_RECEIPT_ID = re.compile(r"[0-9a-f-]{36}")
_KNOWN_BLOCK_KEYS = frozenset(
    {"uid", "string", "children", "open", "create-time", "edit-time", "create-user"}
)
_KNOWN_PAGE_KEYS = frozenset({"uid", "title", "children"})
_UNSUPPORTED_SYNTAX_KINDS = frozenset(
    {"unsupported_field", "unsupported_page_field", "unsupported_macro", "unsupported_media"}
)


class RoamError(ValueError):
    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class _Plan:
    additions: tuple[Page, ...]
    report: dict[str, Any]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _strict_json(raw: bytes) -> Any:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise RoamError("malformed_archive", "duplicate JSON key")
            result[key] = value
        return result

    def reject(value):
        raise RoamError("malformed_archive", f"invalid constant {value}")

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=reject)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise RoamError("malformed_archive", "invalid JSON") from exc


def _source(path: Path) -> bytes:
    if not path.is_absolute():
        raise RoamError("invalid_source", "absolute source path required")
    try:
        if path.resolve() != path:
            raise RoamError("invalid_source", "symlink source")
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise RoamError("invalid_source", "regular JSON source required")
            data = stream.read(_MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        raise RoamError("source_unavailable", "cannot read JSON source") from exc
    if len(data) > _MAX_SOURCE_BYTES:
        raise RoamError("archive_limit", "JSON exceeds byte limit")
    return data


def _string(value: Any, name: str, *, maximum: int = _MAX_TEXT) -> str:
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise RoamError("malformed_archive", name)
    return value


def _children(node: dict) -> list:
    children = node.get("children", [])
    if not isinstance(children, list):
        raise RoamError("malformed_archive", "children must be an array")
    return children


def _identity(node: Any) -> str:
    if not isinstance(node, dict):
        raise RoamError("malformed_archive", "node must be an object")
    uid = node.get("uid")
    if not isinstance(uid, str) or not _UID.fullmatch(uid):
        raise RoamError("malformed_archive", "invalid or missing Roam UID")
    return uid


def _block_id(uid: str) -> str:
    return f"roam-block-{uid}"


def _page_id(uid: str) -> str:
    return f"roam-page-{uid}"


def _page_payload(page: Page) -> dict[str, Any]:
    return {
        "id": page.id,
        "title": page.title,
        "blocks": [
            {
                "id": block.id,
                "text": block.text,
                "references": block.references,
                "metadata": block.metadata,
            }
            for block in page.blocks
        ],
    }


def _block_text(text: str) -> str:
    if "((" not in text:
        return text
    code = code_spans(text)

    def rewrite(match):
        if in_fence(code, match.start()):
            return match.group()
        embed, macro, block = match.groups()
        if macro is not None:
            return macro
        uid = embed or block
        if not _UID.fullmatch(uid):
            return match.group()
        token = f"(({_block_id(uid)}))"
        return "{{embed: " + token + "}}" if embed else token

    # Preserve unsupported macro spans verbatim. The original source is also
    # retained in metadata when a supported block reference changes spelling.
    return _TOKEN.sub(rewrite, text)


def _imported(page: Page) -> Page:
    """PAGE without the bindings of its tags and keys and without its writers, which an import does not write."""
    blocks = []
    for block in page.blocks:
        metadata = json.loads(block.metadata) if block.metadata else {}
        metadata.pop(AUTHORSHIP_KEY, None)
        bindings = metadata.pop("notebook_links", None) or {}
        kept = {token: target for token, target in bindings.items() if token.startswith("[[")}
        if kept:
            metadata["notebook_links"] = kept
        blocks.append(replace(block, metadata=_json_bytes(metadata).decode()))
    return replace(page, blocks=tuple(blocks))


def _build(snapshot: ProjectSnapshot, raw: bytes) -> _Plan:
    archive = _strict_json(raw)
    if not isinstance(archive, list):
        raise RoamError("malformed_archive", "expected page array")
    if len(archive) > _MAX_PAGES:
        raise RoamError("archive_limit", "too many pages")

    pages: list[Page] = []
    seen: set[str] = set()
    duplicate_count = 0
    walked_blocks = 0
    warnings: list[dict[str, str]] = []
    warning_count = 0
    unsupported_syntax_count = 0

    def warn(kind: str, uid: str, detail: str):
        nonlocal warning_count, unsupported_syntax_count
        warning_count += 1
        if kind in _UNSUPPORTED_SYNTAX_KINDS:
            unsupported_syntax_count += 1
        if len(warnings) < _MAX_REPORT:
            warnings.append({"kind": kind, "uid": uid, "detail": detail})

    def register(uid: str) -> bool:
        nonlocal duplicate_count
        if uid in seen:
            duplicate_count += 1
            warn("duplicate_uid", uid, "UID occurs more than once")
            return False
        seen.add(uid)
        return True

    def walk(nodes: list, parent: str | None, depth: int, blocks: list[Block]) -> None:
        nonlocal walked_blocks
        if depth > _MAX_DEPTH:
            raise RoamError("archive_limit", "outline depth exceeds limit")
        for item in nodes:
            walked_blocks += 1
            if walked_blocks > _MAX_BLOCKS:
                raise RoamError("archive_limit", "too many blocks")
            uid = _identity(item)
            if not register(uid):
                continue
            text = _string(item.get("string"), "block text")
            rendered = _block_text(text)
            metadata: dict[str, Any] = {"parent_id": parent, "roam_uid": uid}
            if rendered != text:
                metadata["roam_original_text"] = text
            if item.get("open") is False:
                metadata["collapsed"] = True
            for source, target in (
                ("create-time", "roam_created_at_ms"),
                ("edit-time", "roam_edited_at_ms"),
                ("create-user", "roam_author"),
            ):
                if source in item:
                    value = item[source]
                    if type(value) in (int, str):
                        metadata[target] = value
                    else:
                        warn("unsupported_field", uid, source)
            unknown = set(item) - _KNOWN_BLOCK_KEYS
            for name in sorted(unknown):
                warn("unsupported_field", uid, name)
            if "{{" in text:
                task = line_task(text)
                code = code_spans(text)
                for macro in _MACRO.finditer(text, 0 if task is None else task.end):
                    if not _EMBED_BLOCK.fullmatch(macro.group()) and not in_fence(code, macro.start()):
                        warn("unsupported_macro", uid, cut_text(macro.group(), LIMITS.notebook_title_chars))
            if ("![" in text or "://" in text) and _MEDIA.search(text):
                warn("unsupported_media", uid, "media reference retained as text")
            encoded = _json_bytes(metadata).decode()
            if len(rendered) > _MAX_TEXT or len(encoded) > _MAX_TEXT:
                raise RoamError(
                    "archive_limit",
                    "translated block or metadata exceeds project limit",
                )
            block = Block(_block_id(uid), rendered, (), encoded)
            blocks.append(block)
            children = _children(item)
            if children:
                walk(children, block.id, depth + 1, blocks)

    for item in archive:
        uid = _identity(item)
        if not register(uid):
            continue
        title = _string(item.get("title"), "page title", maximum=1024)
        if not title.strip():
            raise RoamError("malformed_archive", "empty page title")
        for name in sorted(set(item) - _KNOWN_PAGE_KEYS):
            warn("unsupported_page_field", uid, name)
        blocks: list[Block] = []
        walk(_children(item), None, 0, blocks)
        pages.append(Page(_page_id(uid), title, tuple(blocks)))

    # Bind only against the imported graph so preview and re-import give the
    # same result even if local pages share a title.
    links = NotebookLinks(replace(snapshot, pages=tuple(pages)))
    imports = []
    page_ref_count = 0
    block_ref_count = 0
    unresolved_ref_count = 0
    for page in pages:
        bound = []
        for block in page.blocks:
            outgoing = links.links_from(block.id)
            has_resolved_page_link = False
            for link in outgoing:
                if link.kind == "page":
                    page_ref_count += 1
                    if link.state == LinkState.RESOLVED and link.target is not None:
                        has_resolved_page_link = True
                else:
                    block_ref_count += 1
                if link.target is None or link.state != LinkState.RESOLVED:
                    unresolved_ref_count += 1
                    warn("missing_or_ambiguous_target", block.id, cut_text(link.token, LIMITS.notebook_title_chars))
            candidate = links.bind(block.id) if has_resolved_page_link else block
            bound.append(candidate)
        imports.append(replace(page, blocks=tuple(bound)))

    existing_by_title: dict[str, set[str]] = {}
    for page in snapshot.pages:
        existing_by_title.setdefault(page.title.casefold(), set()).add(page.id)
    imported_by_title: dict[str, list[Page]] = {}
    for page in imports:
        imported_by_title.setdefault(page.title.casefold(), []).append(page)
    colliding_title_keys: set[str] = set()
    colliding_titles: list[str] = []
    for title_key, group in imported_by_title.items():
        imported_ids = {page.id for page in group}
        if len(group) > 1 or bool(existing_by_title.get(title_key, set()) - imported_ids):
            colliding_title_keys.add(title_key)
            colliding_titles.append(group[0].title)
    colliding_titles.sort(key=lambda title: (title.casefold(), title))
    duplicate_page_titles = colliding_titles[:_MAX_REPORT]

    current = {page.id: page for page in snapshot.pages}
    current_ids = {
        snapshot.project_id,
        *current,
        *(block.id for page in snapshot.pages for block in page.blocks),
    }
    additions = []
    statuses: list[dict[str, Any]] = []
    unchanged = conflicts = new_blocks = unchanged_blocks = 0
    total_blocks = 0
    for page in imports:
        total_blocks += len(page.blocks)
        existing = current.get(page.id)
        if existing is not None and (existing == page or _imported(existing) == _imported(page)):
            status = "unchanged"
            unchanged += 1
            unchanged_blocks += len(page.blocks)
        elif existing is not None or any(block.id in current_ids for block in page.blocks):
            status = "conflicting"
            conflicts += 1
        else:
            status = "new"
            additions.append(page)
            new_blocks += len(page.blocks)
        statuses.append(
            {
                "id": page.id,
                "title": page.title,
                "status": status,
                "blocks": len(page.blocks),
                "title_collision": page.title.casefold() in colliding_title_keys,
            }
        )
    if len(snapshot.pages) + len(additions) > _MAX_PAGES:
        raise RoamError("archive_limit", "combined project exceeds page limit")
    if sum(len(page.blocks) for page in snapshot.pages) + new_blocks > 65536:
        raise RoamError("archive_limit", "combined project exceeds block limit")
    projected = {
        "schema": snapshot.schema,
        "project_id": snapshot.project_id,
        "title": snapshot.title,
        "pages": [_page_payload(page) for page in (*snapshot.pages, *additions)],
    }
    if len(_json_bytes(projected)) > 16 * 1024 * 1024:
        raise RoamError("archive_limit", "combined project exceeds metadata byte limit")
    return _Plan(
        tuple(additions),
        {
            "page_count": len(imports),
            "block_count": total_blocks,
            "new_pages": len(additions),
            "new_blocks": new_blocks,
            "unchanged_pages": unchanged,
            "unchanged_blocks": unchanged_blocks,
            "conflicting_pages": conflicts,
            "duplicate_uids": duplicate_count,
            "duplicate_page_titles": duplicate_page_titles,
            "page_ref_count": page_ref_count,
            "block_ref_count": block_ref_count,
            "unresolved_ref_count": unresolved_ref_count,
            "unsupported_syntax_count": unsupported_syntax_count,
            "unsupported_or_missing_count": warning_count,
            "warnings": warnings,
            "pages": statuses,
            "can_import": not conflicts and not duplicate_count,
        },
    )


@contextmanager
def _owner_state(owner: Path, project: NotebookProject):
    if not owner.is_absolute() or owner.resolve() != owner:
        raise RoamError("unsafe_owner", "absolute non-symlink owner directory required")
    root = project.root.resolve()
    if owner == root or owner.is_relative_to(root) or root.is_relative_to(owner):
        raise RoamError("unsafe_owner", "owner state must be disjoint from project")
    if not owner.exists():
        owner.mkdir(mode=0o700)
    metadata = owner.stat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        raise RoamError("unsafe_owner", "owner directory must be private")
    state = owner / "roam"
    state.mkdir(mode=0o700, exist_ok=True)
    metadata = state.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        raise RoamError("unsafe_owner", "Roam state must be private")
    lock = os.open(state / "write.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RoamError("owner_busy", "another import is in progress") from exc
        yield state
    finally:
        let_go(lock)


def _write_receipt(path: Path, receipt: dict) -> None:
    temporary = path.with_name(f".{new_id()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_json_bytes(receipt))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def _receipt(state: Path, receipt_id: Any, snapshot: ProjectSnapshot) -> tuple[Path, dict]:
    if not isinstance(receipt_id, str) or not _RECEIPT_ID.fullmatch(receipt_id):
        raise RoamError("invalid_receipt", "invalid preview ID")
    path = state / f"{receipt_id}.json"
    try:
        data = _strict_json(_source(path))
    except RoamError as exc:
        raise RoamError("invalid_receipt", "preview unavailable") from exc
    if not isinstance(data, dict) or data.get("project_id") != snapshot.project_id:
        raise RoamError("invalid_receipt", "preview belongs to another project")
    return path, data


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Preview, cancel, import, undo, and inspect passive Roam previews and page history."""
    if action == "import_preview":
        # A path is one of the folder the person opened, not of the private notes beside it.
        return roam_import_preview(source_project(project, owner), params)
    if action == "history_list":
        return history_list(project, params)
    if action == "history_diff":
        return history_diff(project, params)
    if action == "history_restore_preview":
        return restore_preview(project, owner, params)
    if action == "history_restore":
        return restore_page(project, owner, params)
    try:
        with _owner_state(owner, project) as state:
            snapshot = project.read()
            if action == "preview":
                source = Path(_string(params.get("path"), "source path", maximum=4096))
                if not source.is_absolute():
                    raise RoamError("invalid_source", "absolute source path required")
                if source == owner or source.is_relative_to(owner) or source.resolve().is_relative_to(owner):
                    raise RoamError("invalid_source", "source must be outside private owner state")
                raw = _source(source)
                plan = _build(snapshot, raw)
                receipt_id = new_id()
                receipt = {
                    "project_id": snapshot.project_id,
                    "base_revision": snapshot.revision,
                    "source": str(source),
                    "digest": hashlib.sha256(raw).hexdigest(),
                    "state": "preview",
                }
                _write_receipt(state / f"{receipt_id}.json", receipt)
                return {
                    "preview_id": receipt_id,
                    "revision": snapshot.revision,
                    **plan.report,
                }
            path, receipt = _receipt(state, params.get("preview_id"), snapshot)
            if action == "cancel":
                if receipt["state"] not in {"preview", "canceled"}:
                    raise RoamError("invalid_state", "only a preview can be canceled")
                receipt["state"] = "canceled"
                _write_receipt(path, receipt)
                return {"state": "canceled"}
            if action == "import":
                if receipt["state"] == "preview":
                    if receipt["base_revision"] != snapshot.revision:
                        raise RoamError("stale_preview", "project changed after preview")
                    raw = _source(Path(receipt["source"]))
                    if hashlib.sha256(raw).hexdigest() != receipt["digest"]:
                        raise RoamError("stale_preview", "source changed after preview")
                    plan = _build(snapshot, raw)
                    if not plan.report["can_import"]:
                        raise RoamError("import_conflict", "resolve conflicts before import")
                    if plan.additions:
                        draft = project.stage_draft(
                            snapshot.revision,
                            title=snapshot.title,
                            pages=(*snapshot.pages, *plan.additions),
                        )
                        receipt.update(state="pending", draft=draft, report=plan.report)
                    else:
                        receipt.update(
                            state="imported",
                            revision=snapshot.revision,
                            report=plan.report,
                        )
                    _write_receipt(path, receipt)
                if receipt["state"] == "pending":
                    committed = project.commit_draft(receipt["draft"])
                    receipt.update(state="imported", revision=committed.revision)
                    _write_receipt(path, receipt)
                if receipt["state"] != "imported":
                    raise RoamError("invalid_state", "preview cannot be imported")
                return {
                    "state": "imported",
                    "revision": receipt["revision"],
                    **receipt["report"],
                }
            if action == "undo":
                if receipt["state"] == "undone":
                    return {"state": "undone", "revision": receipt["base_revision"]}
                if receipt["state"] == "imported":
                    if snapshot.revision != receipt["revision"]:
                        raise RoamError("stale_undo", "project changed since import")
                    before = project.revision(receipt["base_revision"])
                    draft = project.stage_draft(
                        snapshot.revision, title=before.title, pages=before.pages
                    )
                    receipt.update(state="undo_pending", undo_draft=draft)
                    _write_receipt(path, receipt)
                if receipt["state"] != "undo_pending":
                    raise RoamError("invalid_state", "import must complete before undo")
                restored = project.commit_draft(receipt["undo_draft"])
                receipt["state"] = "undone"
                _write_receipt(path, receipt)
                return {"state": "undone", "revision": restored.revision}
            raise RoamError("invalid_action", "unknown Roam action")
    except OSError as exc:
        raise RoamError("owner_io", "cannot access private import state") from exc
