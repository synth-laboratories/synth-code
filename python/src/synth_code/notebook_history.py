"""Passive Roam JSON/EDN import preview and local page/block revision history diff."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import UTC, datetime
from typing import Any

from . import notebook_project as nb_proj
from .credential_files import project_credential
from .limits import LIMITS
from .notebook_project import NotebookProject, Page, ProjectError, ProjectSnapshot
from .notebook_version_changes import page_change, version_records

__all__ = ("HistoryError", "history_diff", "history_list", "history_restore_preview", "roam_import_preview")

_MAX_PREVIEW_BYTES = LIMITS.notebook_history_max_preview_bytes
_MAX_PAGES, _MAX_BLOCKS, _MAX_DEPTH, _MAX_EDN_TOKENS = 4096, 20000, 64, 250000
_MAX_COLLISIONS, _MAX_HISTORY_LIMIT, _MAX_HISTORY_SCAN = 200, 200, 256
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_REV_FILE_RE = re.compile(r"^revision-([0-9a-f]{64})\.json$")
_PAGE_REF_RE, _BLOCK_REF_RE = re.compile(r"\[\[([^\[\]\n]{1,1024})\]\]"), re.compile(r"\(\(([^()\n]{1,1024})\)\)")
_ISO_DAILY_RE, _ROAM_DAILY_UID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$"), re.compile(r"^\d{2}-\d{2}-\d{4}$")
_ROAM_DAILY_TITLE_RE = re.compile(
    r"^(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}(?:st|nd|rd|th), \d{4}$"
)
_EDN_TOKEN = re.compile(
    r'(?P<ws>[\s,]+)|(?P<comment>;[^\n]*)|(?P<str>"(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|[^"\\])*")'
    r'|(?P<set>#\{)|(?P<eval>#=)|(?P<tag>#[A-Za-z][A-Za-z0-9_./-]{0,63})'
    r'|(?P<delim>[\[\]\(\)\{\}])|(?P<atom>[^\s,\[\]\(\)\{\}"#;]+)'
)
_INT_RE, _FLOAT_RE = re.compile(r"^[+-]?\d+$"), re.compile(r"^[+-]?\d+\.\d+(?:[eE][+-]?\d+)?$")
_PREVIEW_PARAMS = frozenset({"payload", "path", "format", "max_pages", "max_blocks"})
_LIST_PARAMS, _DIFF_PARAMS = frozenset({"limit", "page_id"}), frozenset({"page_id", "from_revision", "to_revision"})
_RESTORE_PARAMS = frozenset({"page_id", "target_revision", "expected_current_revision"})


class HistoryError(ValueError):
    """Typed refusal for passive Roam import preview and revision history operations."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _check_params(params: Any, allowed: frozenset[str]) -> dict[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise HistoryError("invalid_params", "parameters must be an object")
    if extra := set(params) - allowed:
        raise HistoryError("invalid_params", f"unexpected parameters: {sorted(extra)}")
    return params


def _require_str(params: dict[str, Any], key: str, *, maximum: int = 256) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise HistoryError("invalid_params", f"{key} must be a non-empty string")
    return value


def _require_revision(params: dict[str, Any], key: str) -> str:
    value = _require_str(params, key, maximum=64)
    if not _DIGEST_RE.fullmatch(value):
        raise HistoryError("invalid_revision", f"{key} must be a 64-character hex digest")
    return value


def _is_daily_note(title: str, uid: str | None) -> bool:
    clean = title.strip()
    return bool(
        _ISO_DAILY_RE.fullmatch(clean) or _ROAM_DAILY_TITLE_RE.fullmatch(clean)
        or (isinstance(uid, str) and _ROAM_DAILY_UID_RE.fullmatch(uid))
    )


def _field(node: dict[str, Any], *keys: str) -> Any:
    return next((node[k] for k in keys if k in node), None)


def _read_confined_file(project: NotebookProject, rel_path: str) -> bytes:
    if not rel_path or len(rel_path) > 1024 or any(c in rel_path for c in ("\x00", "\\", ":")) or rel_path.startswith("/"):
        raise HistoryError("unsafe_path", "project-relative regular file path required")
    parts = rel_path.split("/")
    if len(parts) > 32 or any(not p or p in {".", "..", ".synth-notebook", ".synth-evidence"} for p in parts):
        raise HistoryError("unsafe_path", "path traversal or metadata directory refused")
    if project_credential(project.root, rel_path) is not None:
        raise HistoryError("unsafe_path", "a credential file is never exported")
    try:
        with nb_proj._open_root(project.root) as root_fd:
            dir_fd = os.dup(root_fd)
            try:
                for seg in parts[:-1]:
                    child_fd = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
                    os.close(dir_fd)
                    dir_fd = child_fd
                file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)
            with os.fdopen(file_fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise HistoryError("unsafe_path", "regular non-symlink source file required")
                data = stream.read(_MAX_PREVIEW_BYTES + 1)
    except HistoryError:
        raise
    except (OSError, ProjectError) as exc:
        raise HistoryError("source_unavailable", "confined export file unavailable") from exc
    if len(data) > _MAX_PREVIEW_BYTES:
        raise HistoryError("payload_too_large", "export payload exceeds preview byte limit")
    return data


def _strict_json(raw: bytes) -> Any:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for k, v in items:
            if k in result:
                raise HistoryError("malformed_export", "duplicate JSON key")
            result[k] = v
        return result

    def reject(constant: str) -> None:
        raise HistoryError("malformed_export", f"invalid JSON constant {constant}")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=reject)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise HistoryError("malformed_export", "invalid Roam JSON export") from exc


def _parse_edn(text: str) -> Any:
    """Passive, zero-execution bounded EDN parser supporting Roam EDN exports."""
    tokens: list[tuple[str, str]] = []
    pos, end = 0, len(text)
    while pos < end:
        match = _EDN_TOKEN.match(text, pos)
        if match is None:
            raise HistoryError("malformed_export", "invalid EDN syntax")
        kind, pos = match.lastgroup, match.end()
        if kind in {"ws", "comment"}:
            continue
        if kind == "eval":
            raise HistoryError("malformed_export", "EDN eval reader macro refused")
        assert kind is not None
        tokens.append((kind, match.group()))
        if len(tokens) > _MAX_EDN_TOKENS:
            raise HistoryError("archive_limit", "EDN token limit exceeded")
    idx = 0

    def parse_val(depth: int) -> Any:
        nonlocal idx
        if depth > _MAX_DEPTH:
            raise HistoryError("archive_limit", "EDN nesting exceeds depth limit")
        if idx >= len(tokens):
            raise HistoryError("malformed_export", "unexpected end of EDN")
        kind, val = tokens[idx]
        idx += 1
        if kind == "str":
            try:
                return json.loads(val)
            except ValueError as exc:
                raise HistoryError("malformed_export", "invalid EDN string") from exc
        if kind == "tag":
            return parse_val(depth + 1)
        if kind == "set" or (kind == "delim" and val in {"[", "("}):
            close = "}" if kind == "set" else ("]" if val == "[" else ")")
            items: list[Any] = []
            while idx < len(tokens) and tokens[idx] != ("delim", close):
                items.append(parse_val(depth + 1))
            if idx >= len(tokens):
                raise HistoryError("malformed_export", "unterminated EDN collection")
            idx += 1
            return items
        if kind == "delim" and val == "{":
            mapping: dict[str, Any] = {}
            while idx < len(tokens) and tokens[idx] != ("delim", "}"):
                k, v = parse_val(depth + 1), parse_val(depth + 1)
                if not isinstance(k, str) or k in mapping:
                    raise HistoryError("malformed_export", "invalid or duplicate EDN map key")
                mapping[k] = v
            if idx >= len(tokens):
                raise HistoryError("malformed_export", "unterminated EDN map")
            idx += 1
            return mapping
        if kind == "delim":
            raise HistoryError("malformed_export", "unexpected EDN delimiter")
        if val in {"nil", "true", "false"}:
            return {"nil": None, "true": True, "false": False}[val]
        if val.startswith(":"):
            return val[1:]
        return int(val) if _INT_RE.fullmatch(val) else (float(val) if _FLOAT_RE.fullmatch(val) else val)

    result = parse_val(0)
    if idx != len(tokens):
        raise HistoryError("malformed_export", "trailing EDN content")
    return result


def _load_preview_source(project: NotebookProject, parsed: dict[str, Any]) -> tuple[bytes, str]:
    fmt = parsed.get("format")
    if fmt is not None and fmt not in {"json", "edn"}:
        raise HistoryError("invalid_params", "format must be 'json' or 'edn'")
    if "path" in parsed:
        rel_path = _require_str(parsed, "path", maximum=1024)
        return _read_confined_file(project, rel_path), fmt or ("edn" if rel_path.lower().endswith(".edn") else "json")
    payload = parsed["payload"]
    if isinstance(payload, list):
        if fmt == "edn":
            raise HistoryError("invalid_params", "EDN format requires string payload")
        raw, detected = _json_bytes(payload), "json"
    elif isinstance(payload, str):
        raw, stripped = payload.encode("utf-8"), payload.lstrip()
        detected = fmt or ("edn" if stripped.startswith("[") and "{:" in stripped[:256] else "json")
    else:
        raise HistoryError("invalid_params", "payload must be a string or page array")
    if len(raw) > _MAX_PREVIEW_BYTES:
        raise HistoryError("payload_too_large", "export payload exceeds preview byte limit")
    return raw, detected


def roam_import_preview(project: NotebookProject, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Passively inspect a bounded Roam JSON/EDN export without mutating the project."""
    parsed = _check_params(params, _PREVIEW_PARAMS)
    if ("payload" in parsed) == ("path" in parsed):
        raise HistoryError("invalid_params", "provide exactly one of payload or path")
    max_pages, max_blocks = parsed.get("max_pages", _MAX_PAGES), parsed.get("max_blocks", _MAX_BLOCKS)
    if type(max_pages) is not int or not 1 <= max_pages <= _MAX_PAGES:
        raise HistoryError("invalid_params", f"max_pages must be in 1..{_MAX_PAGES}")
    if type(max_blocks) is not int or not 1 <= max_blocks <= _MAX_BLOCKS:
        raise HistoryError("invalid_params", f"max_blocks must be in 1..{_MAX_BLOCKS}")
    raw, detected = _load_preview_source(project, parsed)
    archive = _parse_edn(raw.decode("utf-8")) if detected == "edn" else _strict_json(raw)
    if not isinstance(archive, list):
        raise HistoryError("malformed_export", "expected top-level page array")

    snapshot = project.read()
    existing_by_title, existing_ids = {p.title.casefold(): p.id for p in snapshot.pages}, {p.id for p in snapshot.pages}
    counts = [0, 0, 0, 0, 0]  # pages, blocks, daily_notes, page_refs, block_refs
    truncated, seen_titles, colliding_pages, seen_col = False, set(), [], set()

    def add_col(title: str, reason: str, existing_id: str | None) -> None:
        key = (title.casefold(), reason)
        if key not in seen_col and len(colliding_pages) < _MAX_COLLISIONS:
            seen_col.add(key)
            colliding_pages.append({"title": title, "reason": reason, "existing_page_id": existing_id})

    def walk_blocks(children: Any, depth: int) -> None:
        nonlocal truncated
        if depth > _MAX_DEPTH:
            raise HistoryError("archive_limit", "outline depth exceeds limit")
        if children is None:
            return
        if not isinstance(children, list):
            raise HistoryError("malformed_export", "children must be an array")
        for node in children:
            if counts[1] >= max_blocks:
                truncated = True
                return
            if not isinstance(node, dict):
                raise HistoryError("malformed_export", "block node must be an object")
            text = _field(node, "string", "block/string")
            text = "" if text is None else text
            if not isinstance(text, str):
                raise HistoryError("malformed_export", "block string must be text")
            counts[1] += 1
            if "[[" in text:
                counts[3] += len(_PAGE_REF_RE.findall(text))
            if "((" in text:
                counts[4] += len(_BLOCK_REF_RE.findall(text))
            if sub := _field(node, "children", "block/children"):
                walk_blocks(sub, depth + 1)
                if truncated:
                    return

    for item in archive:
        if counts[0] >= max_pages:
            truncated = True
            break
        if not isinstance(item, dict):
            raise HistoryError("malformed_export", "page entry must be an object")
        title = _field(item, "title", "node/title")
        if not isinstance(title, str) or not title.strip() or len(title) > 1024:
            raise HistoryError("malformed_export", "invalid or missing page title")
        uid = _field(item, "uid", "block/uid")
        if uid is not None and not isinstance(uid, str):
            raise HistoryError("malformed_export", "page uid must be a string")
        counts[0] += 1
        counts[2] += int(_is_daily_note(title, uid))
        title_cf = title.casefold()
        if title_cf in seen_titles:
            add_col(title, "duplicate_in_export", None)
        seen_titles.add(title_cf)
        if uid is not None and f"roam-page-{uid}" in existing_ids:
            add_col(title, "existing_id", f"roam-page-{uid}")
        elif title_cf in existing_by_title:
            add_col(title, "existing_title", existing_by_title[title_cf])
        walk_blocks(_field(item, "children", "block/children"), 0)

    colliding_pages.sort(key=lambda c: (c["title"].casefold(), c["reason"]))
    basis = {
        "schema": "synth.roam-import-preview.v1", "project_id": snapshot.project_id,
        "project_revision": snapshot.revision, "source_sha256": hashlib.sha256(raw).hexdigest(),
        "format": detected, "pages_count": counts[0], "blocks_count": counts[1], "truncated": truncated,
    }
    return {
        "pages_count": counts[0], "blocks_count": counts[1], "daily_notes_count": counts[2],
        "page_refs_count": counts[3], "block_refs_count": counts[4],
        "colliding_pages": colliding_pages, "truncated": truncated,
        "preview_digest": hashlib.sha256(_json_bytes(basis)).hexdigest(),
        "zero_execution": True, "format": detected, "project_revision": snapshot.revision,
    }


def _read_revision_entry(directory: int, filename: str, expected: str) -> tuple[int, ProjectSnapshot]:
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError as exc:
        raise HistoryError("unsafe_revision", "revision entry unreadable or symlinked") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise HistoryError("unsafe_revision", "revision entry must be a regular file")
        raw = stream.read(nb_proj._MAX_BYTES + 1)
    if len(raw) > nb_proj._MAX_BYTES:
        raise HistoryError("archive_limit", "revision exceeds byte limit")
    try:
        snap = nb_proj._decode(raw)
    except ProjectError as exc:
        raise HistoryError("invalid_revision", "corrupt retained revision") from exc
    if snap.revision != expected:
        raise HistoryError("invalid_revision", "retained revision digest mismatch")
    return info.st_mtime_ns, snap


def _revision_summary(prev: ProjectSnapshot | None, curr: ProjectSnapshot) -> str:
    curr_blocks = sum(len(p.blocks) for p in curr.pages)
    if prev is None:
        return f"Initial ({len(curr.pages)} pages, {curr_blocks} blocks)"
    prev_p, curr_p = {p.id for p in prev.pages}, {p.id for p in curr.pages}
    prev_b = {b.id: b for p in prev.pages for b in p.blocks}
    curr_b = {b.id: b for p in curr.pages for b in p.blocks}
    deltas = [
        (len(curr_p - prev_p), "+", "page"), (len(prev_p - curr_p), "-", "page"),
        (len(curr_b.keys() - prev_b.keys()), "+", "block"), (len(prev_b.keys() - curr_b.keys()), "-", "block"),
    ]
    parts = [f"{s}{n} {w}{'s' if n != 1 else ''}" for n, s, w in deltas if n]
    if mod_b := sum(1 for bid, blk in curr_b.items() if bid in prev_b and prev_b[bid] != blk):
        parts.append(f"~{mod_b} edited")
    return ", ".join(parts) if parts else f"{len(curr.pages)} pages, {curr_blocks} blocks"


def history_list(project: NotebookProject, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """List retained local project snapshots chronologically (O_NOFOLLOW, read-only)."""
    parsed = _check_params(params, _LIST_PARAMS)
    limit = parsed.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= _MAX_HISTORY_LIMIT:
        raise HistoryError("invalid_params", f"limit must be in 1..{_MAX_HISTORY_LIMIT}")
    page_filter = _require_str(parsed, "page_id") if parsed.get("page_id") is not None else None
    try:
        with nb_proj._open_metadata(project._directory) as directory:
            current = nb_proj._decode(nb_proj._read(directory, "project.json"))
            rev_files: list[tuple[int, str, str]] = []
            with os.scandir(directory) as entries:
                for count, entry in enumerate(entries, start=1):
                    if count > nb_proj._MAX_METADATA_ENTRIES:
                        raise HistoryError("archive_limit", "project metadata entry limit exceeded")
                    if match := _REV_FILE_RE.fullmatch(entry.name):
                        written = entry.stat(follow_symlinks=False).st_mtime_ns
                        rev_files.append((written, entry.name, match.group(1)))
            # The latest ones. A revision's name is a digest and says nothing about its age.
            rev_files = sorted(rev_files)[-_MAX_HISTORY_SCAN:]
            loaded: list[tuple[int, ProjectSnapshot]] = []
            for _, filename, rev_hex in rev_files:
                mtime_ns, snap = _read_revision_entry(directory, filename, rev_hex)
                if snap.project_id != current.project_id:
                    raise HistoryError("invalid_revision", "foreign project revision")
                loaded.append((mtime_ns, snap))
            records = version_records(directory, _MAX_HISTORY_SCAN)
    except HistoryError:
        raise
    except (OSError, ProjectError) as exc:
        raise HistoryError("history_unavailable", "cannot read retained revision history") from exc
    versions = {snap.revision: snap for _, snap in loaded}
    loaded.sort(key=lambda x: (x[0], 1 if x[1].revision == current.revision else 0, x[1].revision))
    if page_filter is not None:
        loaded = [item for item in loaded if any(p.id == page_filter for p in item[1].pages)]
    truncated = len(loaded) > limit
    selected = loaded[-limit:] if truncated else loaded
    rows, prev_snap = [], None
    for mtime_ns, snap in selected:
        record = records.get(snap.revision)
        rows.append({
            "made_at": None if record is None else record.made_at,
            "change": None if page_filter is None else page_change(record, versions, snap, page_filter),
            "revision": snap.revision, "timestamp": datetime.fromtimestamp(mtime_ns / 1e9, tz=UTC).isoformat(),
            "page_count": len(snap.pages), "block_count": sum(len(p.blocks) for p in snap.pages),
            "summary": _revision_summary(prev_snap, snap), "is_current": snap.revision == current.revision,
        })
        prev_snap = snap
    return {"current_revision": current.revision, "count": len(rows), "truncated": truncated, "revisions": rows}


def _compute_page_diff(
    page_id: str, from_rev: str, to_rev: str, before: Page | None, after: Page | None
) -> dict[str, Any]:
    b_map = {b.id: b for b in before.blocks} if before is not None else {}
    a_map = {b.id: b for b in after.blocks} if after is not None else {}
    added = [{"block_id": b.id, "text": b.text} for b in (after.blocks if after else ()) if b.id not in b_map]
    removed = [{"block_id": b.id, "text": b.text} for b in (before.blocks if before else ()) if b.id not in a_map]
    modified, unchanged = [], 0
    for b in after.blocks if after else ():
        if (prev_b := b_map.get(b.id)) is None:
            continue
        if prev_b.text != b.text or prev_b.metadata != b.metadata:
            modified.append({"block_id": b.id, "before": prev_b.text, "after": b.text})
        else:
            unchanged += 1
    t_before, t_after = (before.title if before else None), (after.title if after else None)
    return {
        "page_id": page_id, "from_revision": from_rev, "to_revision": to_rev,
        "title_before": t_before, "title_after": t_after, "title_changed": t_before != t_after,
        "added": added, "removed": removed, "modified": modified, "unchanged_count": unchanged,
    }


def history_diff(project: NotebookProject, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute a structured block-level diff between two retained revisions for a page."""
    parsed = _check_params(params, _DIFF_PARAMS)
    page_id = _require_str(parsed, "page_id")
    from_rev, to_rev = _require_revision(parsed, "from_revision"), _require_revision(parsed, "to_revision")
    try:
        from_snap, to_snap = project.revision(from_rev), project.revision(to_rev)
    except ProjectError as exc:
        raise HistoryError("unknown_revision", "requested revision unavailable") from exc
    before = next((p for p in from_snap.pages if p.id == page_id), None)
    after = next((p for p in to_snap.pages if p.id == page_id), None)
    if before is None and after is None:
        raise HistoryError("unknown_page", f"page {page_id} not present in either revision")
    return _compute_page_diff(page_id, from_rev, to_rev, before, after)


def history_restore_preview(project: NotebookProject, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read-only preview of restoring a page to an older revision with approval_digest."""
    parsed = _check_params(params, _RESTORE_PARAMS)
    page_id, target_rev = _require_str(parsed, "page_id"), _require_revision(parsed, "target_revision")
    expected = _require_revision(parsed, "expected_current_revision") if parsed.get("expected_current_revision") is not None else None
    try:
        current, target = project.read(), project.revision(target_rev)
    except ProjectError as exc:
        raise HistoryError("unknown_revision", "requested revision unavailable") from exc
    if expected is not None and expected != current.revision:
        raise HistoryError("concurrent_edit", "project changed after history was inspected")
    target_page = next((p for p in target.pages if p.id == page_id), None)
    if target_page is None:
        raise HistoryError("unknown_page", "page does not exist in target revision")
    current_page = next((p for p in current.pages if p.id == page_id), None)
    diff = _compute_page_diff(page_id, current.revision, target_rev, current_page, target_page)
    page_payload = {
        "id": target_page.id, "title": target_page.title,
        "blocks": [{"id": b.id, "text": b.text, "references": b.references, "metadata": b.metadata} for b in target_page.blocks],
    }
    basis = {
        "schema": "synth.notebook-history-restore.v1", "project_id": current.project_id,
        "page_id": page_id, "current_revision": current.revision, "target_revision": target_rev,
        "target_page_digest": hashlib.sha256(_json_bytes(page_payload)).hexdigest(),
    }
    return {
        "page_id": page_id, "page_title": target_page.title,
        "current_revision": current.revision, "target_revision": target_rev,
        "approval_digest": hashlib.sha256(_json_bytes(basis)).hexdigest(),
        "read_only": True, "concurrent_edit_checked": expected is not None,
        "has_changes": current_page != target_page,
        "would_overwrite_blocks": len(diff["removed"]) + len(diff["modified"]), "diff": diff,
    }
