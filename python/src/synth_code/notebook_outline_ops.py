"""Power-user outline mutations, autocomplete ranking, and Studio outline RPCs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .limits import LIMITS
from .notebook_links import NotebookLinks
from .notebook_outline_html import with_html_levels
from .notebook_outline_paste import build_pasted_blocks, parse_structured_paste
from .notebook_page_blocks import parts_wire
from .notebook_page_macros import macros_before
from .notebook_project import Block, NotebookProject, Page, ProjectSnapshot

if TYPE_CHECKING:
    from .notebook_outline import OutlineEditor

__all__ = (
    "AutocompleteCandidate",
    "MovePosition",
    "compute_bulk_delete",
    "compute_bulk_indent",
    "compute_bulk_outdent",
    "compute_move_block",
    "format_markdown_outline",
    "handle",
    "parse_move_position",
    "paste_structured_blocks",
    "rank_autocomplete",
)

_MAX_AUTOCOMPLETE_LIMIT = LIMITS.notebook_outline_ops_max_autocomplete_limit
_MAX_BULK_IDS = LIMITS.notebook_outline_ops_max_bulk_ids
_EXCERPT_MAX = LIMITS.notebook_outline_ops_excerpt_max
_MAX_DEPTH = LIMITS.notebook_outline_ops_max_depth
_MAX_BLOCKS = LIMITS.notebook_outline_ops_max_blocks


class MovePosition(StrEnum):
    BEFORE = "before"
    AFTER = "after"
    CHILD = "child"


@dataclass(frozen=True, slots=True)
class AutocompleteCandidate:
    kind: str
    page_id: str
    block_id: str | None
    title: str
    excerpt: str
    insert_token: str
    score: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "page_id": self.page_id,
            "block_id": self.block_id,
            "title": self.title,
            "excerpt": self.excerpt,
            "insert_token": self.insert_token,
            "score": self.score,
        }


def parse_move_position(raw: object) -> MovePosition:
    from .notebook_outline import OutlineError, OutlineErrorCode

    if isinstance(raw, MovePosition):
        return raw
    if not isinstance(raw, str):
        raise OutlineError(OutlineErrorCode.MOVE_PLACE, "invalid move position")
    try:
        return MovePosition(raw)
    except ValueError as exc:
        raise OutlineError(OutlineErrorCode.MOVE_PLACE, "invalid move position") from exc


def _scan_outline(
    blocks: Sequence[Block],
) -> tuple[dict[str, int], dict[str, str | None], list[dict[str, Any]]]:
    """Validate outline invariants and parse block metadata in one O(N) pass."""
    from .notebook_outline import OutlineError, OutlineErrorCode, block_metadata

    if len(blocks) > _MAX_BLOCKS:
        raise OutlineError(OutlineErrorCode.LIMIT, "too many outline blocks")
    trail: list[str] = []
    depths: dict[str, int] = {}
    parents: dict[str, str | None] = {}
    metas: list[dict[str, Any]] = []
    for block in blocks:
        meta = block_metadata(block)
        parent = meta.get("parent_id")
        if parent is not None and not isinstance(parent, str):
            raise OutlineError(OutlineErrorCode.PARENT_DATA, "invalid parent identity")
        if parent is None:
            trail.clear()
        else:
            if parent not in trail:
                raise OutlineError(OutlineErrorCode.APART_FROM_PARENT, "noncontiguous or missing parent")
            while trail[-1] != parent:
                trail.pop()
        if block.id in depths:
            raise OutlineError(OutlineErrorCode.BLOCK_TWICE, "duplicate block")
        depth = len(trail)
        if depth > _MAX_DEPTH:
            raise OutlineError(OutlineErrorCode.LIMIT, "outline depth")
        depths[block.id] = depth
        parents[block.id] = parent
        metas.append(meta)
        trail.append(block.id)
    return depths, parents, metas


def _subtree_end_from_depths(
    blocks: Sequence[Block], depths: dict[str, int], index: int
) -> int:
    depth = depths[blocks[index].id]
    end = index + 1
    while end < len(blocks) and depths[blocks[end].id] > depth:
        end += 1
    return end


def _top_level_selection(
    blocks: Sequence[Block],
    block_ids: Sequence[str],
    *,
    parents: dict[str, str | None] | None = None,
) -> list[str]:
    from .notebook_outline import OutlineError, OutlineErrorCode, _parent

    if not block_ids:
        raise OutlineError(OutlineErrorCode.NO_SELECTION, "empty block selection")
    if len(block_ids) > _MAX_BULK_IDS:
        raise OutlineError(OutlineErrorCode.LIMIT, "too many selected blocks")
    by_id = {block.id: block for block in blocks}
    selected: set[str] = set()
    for bid in block_ids:
        if not isinstance(bid, str) or bid not in by_id:
            raise OutlineError(OutlineErrorCode.MISSING, "block")
        selected.add(bid)

    parent_map = parents if parents is not None else {block.id: _parent(block) for block in blocks}

    def has_selected_ancestor(bid: str) -> bool:
        cursor = parent_map.get(bid)
        seen: set[str] = set()
        while cursor is not None and cursor not in seen:
            if cursor in selected:
                return True
            seen.add(cursor)
            cursor = parent_map.get(cursor)
        return False

    return [
        block.id
        for block in blocks
        if block.id in selected and not has_selected_ancestor(block.id)
    ]


def compute_bulk_indent(
    blocks: Sequence[Block], block_ids: Sequence[str]
) -> tuple[Block, ...]:
    from .notebook_outline import OutlineError, OutlineErrorCode, _metadata_update

    _, parents, _ = _scan_outline(blocks)
    roots = _top_level_selection(blocks, block_ids, parents=parents)
    working = list(blocks)
    index_by_id = {block.id: idx for idx, block in enumerate(working)}
    moved = 0
    for root_id in roots:
        index = index_by_id[root_id]
        parent = parents[root_id]
        target_parent: str | None = None
        for pos in range(index - 1, -1, -1):
            prev_id = working[pos].id
            if parents[prev_id] == parent:
                target_parent = prev_id
                break
            if prev_id == parent:
                break
        if target_parent is None:
            continue
        working[index] = _metadata_update(working[index], parent_id=target_parent)
        parents[root_id] = target_parent
        moved += 1
    if moved == 0:
        raise OutlineError(OutlineErrorCode.NO_PREVIOUS, "no previous sibling")
    result = tuple(working)
    _scan_outline(result)
    return result


def compute_bulk_outdent(
    blocks: Sequence[Block], block_ids: Sequence[str]
) -> tuple[Block, ...]:
    from .notebook_outline import OutlineError, OutlineErrorCode, _metadata_update

    depths, parents, _ = _scan_outline(blocks)
    roots = _top_level_selection(blocks, block_ids, parents=parents)
    working = list(blocks)
    moved = 0
    for root_id in reversed(roots):
        index = next(i for i, b in enumerate(working) if b.id == root_id)
        parent_id = parents[root_id]
        if parent_id is None:
            continue
        end = _subtree_end_from_depths(working, depths, index)
        parent_index = next(i for i, b in enumerate(working) if b.id == parent_id)
        parent_end = _subtree_end_from_depths(working, depths, parent_index)
        grandparent = parents[parent_id]
        updated_root = _metadata_update(working[index], parent_id=grandparent)
        for pos in range(index, end):
            depths[working[pos].id] -= 1
        parents[root_id] = grandparent
        working = [
            *working[:index],
            *working[end:parent_end],
            updated_root,
            *working[index + 1 : end],
            *working[parent_end:],
        ]
        moved += 1
    if moved == 0:
        raise OutlineError(OutlineErrorCode.TOP_LEVEL, "root block")
    result = tuple(working)
    _scan_outline(result)
    return result


def compute_bulk_delete(
    blocks: Sequence[Block], block_ids: Sequence[str]
) -> tuple[tuple[Block, ...], tuple[str, ...]]:
    depths, parents, _ = _scan_outline(blocks)
    roots = set(_top_level_selection(blocks, block_ids, parents=parents))
    removed_indices: set[int] = set()
    for index, block in enumerate(blocks):
        if block.id in roots:
            end = _subtree_end_from_depths(blocks, depths, index)
            removed_indices.update(range(index, end))
    remaining = tuple(b for i, b in enumerate(blocks) if i not in removed_indices)
    removed_ids = tuple(b.id for i, b in enumerate(blocks) if i in removed_indices)
    _scan_outline(remaining)
    return remaining, removed_ids


def compute_move_block(
    blocks: Sequence[Block],
    block_id: str,
    target_id: str,
    position: MovePosition | str,
) -> tuple[Block, ...]:
    from .notebook_outline import OutlineError, OutlineErrorCode, _metadata_update

    pos = parse_move_position(position)
    depths, parents, _ = _scan_outline(blocks)
    by_index = {block.id: idx for idx, block in enumerate(blocks)}
    if block_id not in by_index or target_id not in by_index:
        raise OutlineError(OutlineErrorCode.MISSING, "block")
    index = by_index[block_id]
    end = _subtree_end_from_depths(blocks, depths, index)
    target_index = by_index[target_id]
    if index <= target_index < end:
        raise OutlineError(OutlineErrorCode.INTO_ITSELF, "cannot move block into its own subtree")

    target_block = blocks[target_index]
    new_parent = target_block.id if pos is MovePosition.CHILD else parents[target_id]
    moved_root = _metadata_update(blocks[index], parent_id=new_parent)
    subtree = (moved_root, *blocks[index + 1 : end])
    remaining = (*blocks[:index], *blocks[end:])
    target_pos = next(i for i, b in enumerate(remaining) if b.id == target_id)
    if pos is MovePosition.BEFORE:
        destination = target_pos
    elif pos is MovePosition.AFTER:
        destination = _subtree_end_from_depths(remaining, depths, target_pos)
    else:
        destination = target_pos + 1
    updated = (*remaining[:destination], *subtree, *remaining[destination:])
    _scan_outline(updated)
    return updated


def compute_bulk_move(
    blocks: Sequence[Block],
    block_ids: Sequence[str],
    target_id: str,
    position: MovePosition | str,
) -> tuple[Block, ...]:
    """The selected blocks, with what is under them, in page order at one place.

    The target may be a selected block: its own place is then the place meant.
    """
    from .notebook_outline import OutlineError, OutlineErrorCode, _metadata_update

    pos = parse_move_position(position)
    depths, parents, _ = _scan_outline(blocks)
    roots = set(_top_level_selection(blocks, block_ids, parents=parents))
    target = next((i for i, block in enumerate(blocks) if block.id == target_id), None)
    if target is None:
        raise OutlineError(OutlineErrorCode.MISSING, "block")
    moving = {
        place
        for index, block in enumerate(blocks)
        if block.id in roots
        for place in range(index, _subtree_end_from_depths(blocks, depths, index))
    }
    if target in moving and (pos is MovePosition.CHILD or target_id not in roots):
        raise OutlineError(OutlineErrorCode.INTO_ITSELF, "cannot move blocks into their own subtree")
    if pos is MovePosition.BEFORE:
        place = target
    elif pos is MovePosition.AFTER:
        place = _subtree_end_from_depths(blocks, depths, target)
    else:
        place = target + 1
    parent = target_id if pos is MovePosition.CHILD else parents[target_id]
    moved = [
        _metadata_update(blocks[index], parent_id=parent) if blocks[index].id in roots else blocks[index]
        for index in sorted(moving)
    ]
    updated = (
        *(block for index, block in enumerate(blocks[:place]) if index not in moving),
        *moved,
        *(block for index, block in enumerate(blocks) if index >= place and index not in moving),
    )
    _scan_outline(updated)
    return updated


def format_markdown_outline(
    blocks: Sequence[Block], block_ids: Sequence[str]
) -> str:
    depths, parents, _ = _scan_outline(blocks)
    roots = set(_top_level_selection(blocks, block_ids, parents=parents))
    included: list[Block] = []
    seen: set[str] = set()
    for index, block in enumerate(blocks):
        if block.id in roots and block.id not in seen:
            end = _subtree_end_from_depths(blocks, depths, index)
            for member in blocks[index:end]:
                if member.id not in seen:
                    seen.add(member.id)
                    included.append(member)
    min_depth = min(depths[b.id] for b in included)
    lines: list[str] = []
    for block in included:
        rel = max(0, depths[block.id] - min_depth)
        prefix = "  " * rel + "- "
        parts = block.text.split("\n")
        lines.append(prefix + parts[0])
        cont_prefix = "  " * (rel + 1)
        for cont in parts[1:]:
            lines.append(cont_prefix + cont)
    return "\n".join(lines)


def paste_structured_blocks(
    editor: OutlineEditor,
    page_id: str,
    raw_text: str,
    *,
    anchor_block_id: str | None = None,
    as_children: bool = False,
    author: str | None = None,
) -> tuple[Block, ...]:
    """Parse structured outline paste and splice into page in ONE atomic undo step."""
    parsed = parse_structured_paste(raw_text)
    page = editor.page(page_id)
    updated, created = build_pasted_blocks(
        page.blocks,
        parsed,
        anchor_block_id=anchor_block_id,
        as_children=as_children,
        author=author,
    )
    created = editor.authoring.pasted(created)
    said = {block.id: block for block in created}
    editor._replace_page(replace(page, blocks=tuple(said.get(block.id, block) for block in updated)))
    return created


def _match_score(needle: str, text_cf: str, *, id_cf: str = "") -> int:
    if not needle:
        return 100
    if text_cf == needle or (id_cf and id_cf == needle):
        return 500
    if text_cf.startswith(needle) or (id_cf and id_cf.startswith(needle)):
        return 400
    tokens = [tok for tok in text_cf.replace("-", " ").replace("_", " ").split() if tok]
    if any(tok.startswith(needle) for tok in tokens):
        return 300
    if needle in text_cf or (id_cf and needle in id_cf):
        return 200
    query_tokens = [tok for tok in needle.split() if tok]
    if len(query_tokens) > 1 and all(tok in text_cf for tok in query_tokens):
        return 140
    if len(needle) >= 2:
        pos = 0
        for ch in text_cf:
            if ch == needle[pos]:
                pos += 1
                if pos == len(needle):
                    return 80
    return 0


def _excerpt(text: str, needle: str) -> str:
    if len(text) <= _EXCERPT_MAX:
        return text
    if needle:
        idx = text.casefold().find(needle)
        if idx >= 0:
            start = max(0, idx - 48)
            snippet = text[start : start + _EXCERPT_MAX]
            return ("…" if start > 0 else "") + snippet + ("…" if start + _EXCERPT_MAX < len(text) else "")
    return text[:_EXCERPT_MAX] + "…"


def rank_autocomplete(
    snapshot: ProjectSnapshot,
    query: str,
    kind: str = "reference",
    *,
    limit: int = 20,
    current_page_id: str | None = None,
    exclude_block_id: str | None = None,
) -> tuple[AutocompleteCandidate, ...]:
    if kind not in ("page", "block", "reference"):
        raise ValueError("unsupported_autocomplete_kind")
    if type(limit) is not int or not 1 <= limit <= _MAX_AUTOCOMPLETE_LIMIT:
        raise ValueError("invalid_autocomplete_limit")
    if not isinstance(query, str):
        raise TypeError("invalid_autocomplete_query")

    needle = query.strip().casefold()
    title_counts: dict[str, int] = {}
    for page in snapshot.pages:
        key = page.title.casefold()
        title_counts[key] = title_counts.get(key, 0) + 1

    scored: list[tuple[tuple[int, int, str, str], AutocompleteCandidate]] = []

    if kind in ("page", "reference"):
        for page in snapshot.pages:
            title_cf = page.title.casefold()
            score = _match_score(needle, title_cf, id_cf=page.id.casefold())
            if score <= 0:
                continue
            if current_page_id and page.id == current_page_id:
                score += 10
            ambiguous = title_counts.get(title_cf, 0) > 1
            token = f"[[{page.title}|{page.id}]]" if ambiguous else f"[[{page.title}]]"
            candidate = AutocompleteCandidate(
                kind="page",
                page_id=page.id,
                block_id=None,
                title=page.title,
                excerpt=page.title[:_EXCERPT_MAX],
                insert_token=token,
                score=score,
            )
            scored.append(((-score, len(title_cf), title_cf, page.id), candidate))

    if kind in ("block", "reference"):
        for page in snapshot.pages:
            for block in page.blocks:
                if exclude_block_id and block.id == exclude_block_id:
                    continue
                text_cf = block.text.casefold()
                score = _match_score(needle, text_cf, id_cf=block.id.casefold())
                if score <= 0:
                    continue
                if current_page_id and page.id == current_page_id:
                    score += 15
                candidate = AutocompleteCandidate(
                    kind="block",
                    page_id=page.id,
                    block_id=block.id,
                    title=page.title,
                    excerpt=_excerpt(block.text, needle),
                    insert_token=f"(({block.id}))",
                    score=score,
                )
                scored.append(((-score, len(text_cf), text_cf, block.id), candidate))

    scored.sort(key=lambda item: item[0])
    return tuple(candidate for _, candidate in scored[:limit])


def _require_str(params: dict[str, Any], name: str, *, allow_empty: bool = False) -> str:
    value = params.get(name)
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ValueError("missing_" + name)
    return value


def _require_str_list(params: dict[str, Any], name: str) -> list[str]:
    value = params.get(name)
    if (
        not isinstance(value, list)
        or not value
        or len(value) > _MAX_BULK_IDS
        or any(not isinstance(item, str) or not item for item in value)
    ):
        raise ValueError("invalid_" + name)
    return value


def _serialize_page(
    editor: OutlineEditor,
    page: Page | None,
    *,
    focus_block_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from .notebook_outline import today_title

    snapshot = editor.snapshot
    blocks_out: list[dict[str, Any]] = []
    if page is not None:
        depths, parents, metas = _scan_outline(page.blocks)
        has_links = any("[[" in block.text or "((" in block.text for block in page.blocks)
        links = NotebookLinks(snapshot) if has_links else None
        for block, meta, macros in zip(page.blocks, metas, macros_before(block.text for block in page.blocks), strict=True):
            text = block.text
            display = (
                links.display_text(block.id)
                if links is not None and ("[[" in text or "((" in text)
                else text
            )
            blocks_out.append(
                {
                    "id": block.id,
                    "text": text,
                    "display_text": display,
                    "parts": parts_wire(display),
                    "macros": macros,
                    "parent_id": parents[block.id],
                    "depth": depths[block.id],
                    "collapsed": bool(meta.get("collapsed", False)),
                    "question": "question" in meta,
                    "holds": next((kind for kind in ("view", "widget") if kind in meta), None),
                }
            )
    payload: dict[str, Any] = {
        "project_id": snapshot.project_id,
        "project_title": snapshot.title,
        "revision": snapshot.revision,
        "page_id": page.id if page is not None else None,
        "page_title": page.title if page is not None else today_title(datetime.now(UTC).astimezone().date()),
        "pages": [{"id": p.id, "title": p.title} for p in snapshot.pages],
        "blocks": blocks_out,
        "focus_block_id": focus_block_id,
    }
    if extra:
        payload.update(extra)
    return payload


def _require_expected_revision(params: dict[str, Any], action: str) -> str:
    if action == "paste_blocks":
        exp = params.get("expected_revision")
        rev = params.get("revision")
        if exp is not None and rev is not None:
            if not isinstance(exp, str) or not exp or not isinstance(rev, str) or not rev:
                raise ValueError("missing_expected_revision")
            if exp != rev:
                raise ValueError("conflicting_expected_revision")
            return exp
        chosen = exp if exp is not None else rev
        if not isinstance(chosen, str) or not chosen:
            raise ValueError("missing_expected_revision")
        return chosen
    return _require_str(params, "revision")


def _resolve_page(editor: OutlineEditor, page_id: str | None) -> Page | None:
    if page_id is not None:
        return editor.page(page_id)
    if editor.snapshot.pages:
        return editor.snapshot.pages[0]
    return None


def handle(
    project: NotebookProject, owner: Path, action: str, params: dict[str, Any]
) -> dict[str, Any]:
    """Handle revision-fenced `outline/*` requests for NotebookStudio."""
    from .notebook_authorship_review import owner_authoring
    from .notebook_outline import OutlineEditor

    editor = OutlineEditor(project, authoring=owner_authoring(project, owner))
    if action == "page":
        raw_page_id = params.get("page_id")
        if raw_page_id is not None and not isinstance(raw_page_id, str):
            raise ValueError("invalid_page_id")
        page = _resolve_page(editor, raw_page_id)
        return _serialize_page(editor, page)

    if action == "autocomplete":
        query = params.get("query", "")
        kind = params.get("kind", "reference")
        limit = params.get("limit", 15)
        current_page = params.get("page_id")
        exclude_block = params.get("exclude_block_id")
        if current_page is not None and not isinstance(current_page, str):
            raise ValueError("invalid_page_id")
        if exclude_block is not None and not isinstance(exclude_block, str):
            raise ValueError("invalid_exclude_block_id")
        items = rank_autocomplete(
            editor.snapshot,
            query,
            kind=kind,
            limit=limit,
            current_page_id=current_page,
            exclude_block_id=exclude_block,
        )
        return {
            "revision": editor.snapshot.revision,
            "candidates": [item.to_dict() for item in items],
        }

    if action == "export_markdown":
        page_id = _require_str(params, "page_id")
        block_ids = _require_str_list(params, "block_ids")
        return {
            "revision": editor.snapshot.revision,
            "markdown": editor.format_markdown_outline(page_id, block_ids),
        }

    # Every mutating outline RPC is strictly revision-fenced.
    expected_revision = _require_expected_revision(params, action)
    if expected_revision != editor.snapshot.revision:
        raise ValueError("stale_project_revision")

    if action == "restore":
        target_revision = _require_str(params, "target_revision")
        historical = project.revision(target_revision)
        editor.snapshot = project.save(
            editor.snapshot.revision, title=historical.title, pages=historical.pages
        )
        raw_page_id = params.get("page_id")
        page = None
        if isinstance(raw_page_id, str) and any(p.id == raw_page_id for p in editor.snapshot.pages):
            page = editor.page(raw_page_id)
        elif editor.snapshot.pages:
            page = editor.snapshot.pages[0]
        return _serialize_page(editor, page)

    if action == "append":
        text = _require_str(params, "text", allow_empty=True)
        raw_page_id = params.get("page_id")
        parent_id = params.get("parent_id")
        if parent_id is not None and not isinstance(parent_id, str):
            raise ValueError("invalid_parent_id")
        if raw_page_id is None:
            author = _require_str(params, "author") if "author" in params else None
            created = editor.capture_today(text, author=author)
            page = next(p for p in editor.snapshot.pages if created in p.blocks)
        else:
            page_id = _require_str(params, "page_id")
            created = editor.append_block(page_id, text, parent_id=parent_id)
            page = editor.page(page_id)
        return _serialize_page(editor, page, focus_block_id=created.id)

    page_id = _require_str(params, "page_id")
    if action == "promote_question":
        block_id = _require_str(params, "block_id")
        fields = ("assumptions", "subquestions", "possible_answers", "contrary_evidence", "change_conditions")
        details = {key: _require_str_list(params, key) for key in fields if key in params and params[key] != []}
        editor.promote_question(page_id, block_id, **details)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=block_id)
    if action == "edit":
        block_id = _require_str(params, "block_id")
        text = _require_str(params, "text", allow_empty=True)
        editor.edit_text(page_id, block_id, text)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=block_id)

    if action == "split":
        block_id = _require_str(params, "block_id")
        offset = params.get("offset")
        if type(offset) is not int or offset < 0:
            raise ValueError("invalid_offset")
        edited = params.get("edited_text")
        if edited is not None and not isinstance(edited, str):
            raise ValueError("invalid_edited_text")
        created = editor.split_block(page_id, block_id, offset, edited_text=edited)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=created.id)

    if action == "merge":
        block_id = _require_str(params, "block_id")
        merged = editor.merge_next(page_id, block_id)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=merged.id)

    if action == "paste":
        lines = _require_str(params, "text")
        added = editor.paste_outline(page_id, lines)
        focus = added[0].id if added else None
        return _serialize_page(editor, editor.page(page_id), focus_block_id=focus)

    if action == "paste_blocks":
        anchor_block_id = params.get("anchor_block_id")
        if anchor_block_id is not None and (
            not isinstance(anchor_block_id, str) or not anchor_block_id
        ):
            raise ValueError("invalid_anchor_block_id")
        as_children = params.get("as_children", False)
        if type(as_children) is not bool:
            raise ValueError("invalid_as_children")
        raw_text = params.get("raw_text")
        if not isinstance(raw_text, str):
            raise ValueError("missing_raw_text")
        raw_html = params.get("raw_html")
        if raw_html is not None and not isinstance(raw_html, str):
            raise ValueError("invalid_raw_html")
        created = paste_structured_blocks(
            editor,
            page_id,
            with_html_levels(raw_text, raw_html),
            anchor_block_id=anchor_block_id,
            as_children=as_children,
        )
        focus = created[0].id if created else anchor_block_id
        return _serialize_page(
            editor,
            editor.page(page_id),
            focus_block_id=focus,
            extra={"created_ids": [b.id for b in created], "pasted_count": len(created)},
        )

    if action == "collapse":
        block_id = _require_str(params, "block_id")
        collapsed = params.get("collapsed")
        if type(collapsed) is not bool:
            raise ValueError("invalid_collapsed")
        editor.set_collapsed(page_id, block_id, collapsed)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=block_id)

    if action == "move":
        block_id = _require_str(params, "block_id")
        target_id = _require_str(params, "target_id")
        position = parse_move_position(params.get("position"))
        moved = editor.move_block(page_id, block_id, target_id=target_id, position=position)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=moved.id)

    if action == "bulk_indent":
        block_ids = _require_str_list(params, "block_ids")
        editor.bulk_indent(page_id, block_ids)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=block_ids[0])

    if action == "bulk_outdent":
        block_ids = _require_str_list(params, "block_ids")
        editor.bulk_outdent(page_id, block_ids)
        return _serialize_page(editor, editor.page(page_id), focus_block_id=block_ids[0])

    if action == "bulk_delete":
        block_ids = _require_str_list(params, "block_ids")
        removed = editor.bulk_delete(page_id, block_ids)
        return _serialize_page(
            editor, editor.page(page_id), extra={"removed_ids": list(removed)}
        )

    raise ValueError("unsupported_outline_action")
