"""Structured multi-line and Roam/Markdown outline paste parser and inserter."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from .limits import LIMITS
from .notebook_project import Block, new_id

__all__ = (
    "MAX_DEPTH",
    "MAX_PASTE_BLOCKS",
    "MAX_PASTE_BYTES",
    "ParsedPasteBlock",
    "build_pasted_blocks",
    "leading_indent",
    "parse_structured_paste",
    "push_indent",
    "strip_paste_control_chars",
)

MAX_PASTE_BYTES = LIMITS.notebook_outline_paste_max_paste_bytes
MAX_PASTE_BLOCKS = LIMITS.notebook_outline_paste_max_paste_blocks
_MAX_BLOCK_TEXT = LIMITS.notebook_outline_paste_max_block_text
MAX_DEPTH = LIMITS.notebook_outline_paste_max_depth
_MAX_TOTAL_BLOCKS = LIMITS.notebook_outline_paste_max_total_blocks
_TAB_WIDTH = 4

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SCRIPT_TAG_RE = re.compile(r"<\s*/?\s*script\b", re.IGNORECASE)
_ACTIVE_HTML_RE = re.compile(
    r"(?:<\s*/?\s*(?:iframe|object|embed|svg)\b|(?<![A-Za-z0-9_+.-])(?:javascript|vbscript)\s*:)",
    re.IGNORECASE,
)
_BULLET_RE = re.compile(r"^(?:[-*+•◦▪⁃]|\d{1,4}[.)])\s+(.*)$")
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True, slots=True)
class ParsedPasteBlock:
    """One parsed plain-text outline block with normalized relative nesting depth."""

    text: str
    depth: int


def strip_paste_control_chars(raw_text: str) -> str:
    """Normalize line endings and strip disallowed control characters."""
    if not isinstance(raw_text, str):
        raise TypeError("raw_text must be a string")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_RE.sub("", normalized)


def leading_indent(line: str) -> tuple[int, int]:
    """Return (visual_columns, char_offset) for leading whitespace on a line."""
    cols = 0
    idx = 0
    for ch in line:
        if ch == " ":
            cols += 1
            idx += 1
        elif ch == "\t":
            cols += _TAB_WIDTH
            idx += 1
        else:
            break
    return cols, idx


def _dedent_columns(line: str, max_cols: int) -> str:
    """Strip up to max_cols of leading visual indentation without touching content."""
    if max_cols <= 0 or not line:
        return line
    cols = 0
    idx = 0
    while idx < len(line) and cols < max_cols:
        ch = line[idx]
        if ch == " ":
            cols += 1
            idx += 1
        elif ch == "\t":
            if cols + _TAB_WIDTH <= max_cols:
                cols += _TAB_WIDTH
                idx += 1
            else:
                remaining = _TAB_WIDTH - (max_cols - cols)
                return (" " * remaining) + line[idx + 1 :]
        else:
            break
    return line[idx:]


def _match_fence_open(text: str) -> tuple[str, int] | None:
    match = _FENCE_OPEN_RE.match(text)
    if match is None:
        return None
    marker, info = match.group(1), match.group(2)
    fence_char = marker[0]
    # Per CommonMark, backtick fence info strings cannot contain backticks.
    if fence_char == "`" and "`" in info:
        return None
    return fence_char, len(marker)


def _is_fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.strip()
    if len(stripped) < fence_len:
        return False
    return all(ch == fence_char for ch in stripped)


def push_indent(stack: list[int], col: int) -> int:
    if not stack:
        stack.append(col)
        return 0
    if col > stack[-1]:
        stack.append(col)
        return len(stack) - 1
    while len(stack) > 1 and col < stack[-1]:
        stack.pop()
    if col > stack[-1]:
        stack.append(col)
    elif col < stack[-1]:
        stack[-1] = col
    return len(stack) - 1


def parse_structured_paste(raw_text: str) -> tuple[ParsedPasteBlock, ...]:
    """Deterministically parse plain-text Markdown/Roam outlines into nested blocks.

    Preserves fenced code blocks intact inside a single block, strips NUL/control
    characters, refuses raw HTML `<script>` tags, and enforces byte and block caps.
    """
    from .notebook_outline import OutlineError, OutlineErrorCode

    if not isinstance(raw_text, str):
        raise TypeError("raw_text must be a string")
    if len(raw_text.encode("utf-8")) > MAX_PASTE_BYTES:
        raise OutlineError(OutlineErrorCode.LIMIT, "paste_size_limit_exceeded")

    cleaned = strip_paste_control_chars(raw_text)
    if _SCRIPT_TAG_RE.search(cleaned):
        raise OutlineError(OutlineErrorCode.PASTED_SCRIPT, "html_script_tag_refused")
    if _ACTIVE_HTML_RE.search(cleaned):
        raise OutlineError(OutlineErrorCode.PASTED_ACTIVE, "html_active_content_refused")

    lines = cleaned.split("\n")
    parsed: list[ParsedPasteBlock] = []
    indent_stack: list[int] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue

        indent_cols, char_offset = leading_indent(line)
        body = line[char_offset:]
        fence = _match_fence_open(body)
        dedent_cols = indent_cols

        if fence is None:
            bullet_match = _BULLET_RE.match(body)
            if bullet_match is not None:
                after_bullet = bullet_match.group(1)
                bullet_prefix_len = len(body) - len(after_bullet)
                bullet_fence = _match_fence_open(after_bullet)
                if bullet_fence is not None:
                    fence = bullet_fence
                    body = after_bullet
                    dedent_cols = indent_cols + bullet_prefix_len
                else:
                    body = after_bullet

        if fence is not None:
            fence_char, fence_len = fence
            fence_lines = [body.rstrip()]
            idx += 1
            while idx < total:
                inner = lines[idx]
                fence_lines.append(_dedent_columns(inner, dedent_cols).rstrip())
                idx += 1
                if _is_fence_close(inner, fence_char, fence_len):
                    break
            text = "\n".join(fence_lines)
        else:
            text = body.rstrip()
            idx += 1
            if not text:
                continue

        if len(text) > _MAX_BLOCK_TEXT:
            raise OutlineError(OutlineErrorCode.LIMIT, "paste_block_text_limit_exceeded")

        depth = push_indent(indent_stack, indent_cols)
        if depth > MAX_DEPTH:
            raise OutlineError(OutlineErrorCode.LIMIT, "outline depth")

        parsed.append(ParsedPasteBlock(text=text, depth=depth))
        if len(parsed) > MAX_PASTE_BLOCKS:
            raise OutlineError(OutlineErrorCode.LIMIT, "paste_block_limit_exceeded")

    return tuple(parsed)


def _scan_outline_structure(
    blocks: Sequence[Block],
) -> tuple[dict[str, int], dict[str, str | None]]:
    from .notebook_outline import OutlineError, OutlineErrorCode, block_metadata

    if len(blocks) > _MAX_TOTAL_BLOCKS:
        raise OutlineError(OutlineErrorCode.LIMIT, "too many outline blocks")
    trail: list[str] = []
    depths: dict[str, int] = {}
    parents: dict[str, str | None] = {}
    for block in blocks:
        parent = block_metadata(block).get("parent_id")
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
        if depth > MAX_DEPTH:
            raise OutlineError(OutlineErrorCode.LIMIT, "outline depth")
        depths[block.id] = depth
        parents[block.id] = parent
        trail.append(block.id)
    return depths, parents


def _subtree_end_with_depths(
    blocks: Sequence[Block], depths: dict[str, int], index: int
) -> int:
    base_depth = depths[blocks[index].id]
    end = index + 1
    while end < len(blocks) and depths[blocks[end].id] > base_depth:
        end += 1
    return end


def build_pasted_blocks(
    existing_blocks: Sequence[Block],
    parsed: Sequence[ParsedPasteBlock],
    *,
    anchor_block_id: str | None = None,
    as_children: bool = False,
    author: str | None = None,
) -> tuple[tuple[Block, ...], tuple[Block, ...]]:
    """Build new blocks nested relative to anchor_block_id and splice atomically."""
    from .notebook_outline import OutlineError, OutlineErrorCode

    if not parsed:
        raise OutlineError(OutlineErrorCode.PASTED_NOTHING, "empty_paste")
    if len(parsed) > MAX_PASTE_BLOCKS:
        raise OutlineError(OutlineErrorCode.LIMIT, "paste_block_limit_exceeded")
    if len(existing_blocks) + len(parsed) > _MAX_TOTAL_BLOCKS:
        raise OutlineError(OutlineErrorCode.LIMIT, "too many pasted blocks")

    depths, parents = _scan_outline_structure(existing_blocks)

    if anchor_block_id is None:
        if as_children:
            raise OutlineError(OutlineErrorCode.PASTE_PLACE, "as_children_requires_anchor")
        insert_at = len(existing_blocks)
        base_parent: str | None = None
        base_depth = 0
    else:
        anchor_index = next(
            (i for i, blk in enumerate(existing_blocks) if blk.id == anchor_block_id),
            None,
        )
        if anchor_index is None:
            raise OutlineError(OutlineErrorCode.MISSING, "block")
        insert_at = _subtree_end_with_depths(existing_blocks, depths, anchor_index)
        if as_children:
            base_parent = anchor_block_id
            base_depth = depths[anchor_block_id] + 1
        else:
            base_parent = parents[anchor_block_id]
            base_depth = depths[anchor_block_id]

    max_rel = max(item.depth for item in parsed)
    if base_depth + max_rel > MAX_DEPTH:
        raise OutlineError(OutlineErrorCode.LIMIT, "outline depth")

    created_at = datetime.now(UTC).isoformat()
    created: list[Block] = []
    rel_stack: list[str] = []
    for item in parsed:
        if item.depth > len(rel_stack):
            raise OutlineError(OutlineErrorCode.PASTED_LEVEL, "invalid pasted nesting")
        parent_id = base_parent if item.depth == 0 else rel_stack[item.depth - 1]
        block_id = new_id()
        meta = json.dumps(
            {"author": author, "created_at": created_at, "parent_id": parent_id},
            sort_keys=True,
            separators=(",", ":"),
        )
        block = Block(block_id, item.text, (), meta)
        created.append(block)
        rel_stack[item.depth :] = [block_id]

    updated = (*existing_blocks[:insert_at], *created, *existing_blocks[insert_at:])
    return updated, tuple(created)
