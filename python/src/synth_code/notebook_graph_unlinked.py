"""Unlinked reference discovery, revision-fenced promotion, and graph summaries."""

from __future__ import annotations

import re
from typing import Any

from .limits import LIMITS
from .notebook_authorship import after_rewrite, with_authors
from .notebook_limited import Part, first, limited_wire
from .notebook_links import Link, NotebookLinks
from .notebook_outline import OutlineEditor
from .notebook_project import NotebookProject, Page

__all__ = (
    "build_graph_summary", "code_spans", "discover_unlinked_mentions", "link_unlinked_mention",
)

_UNLINKED_PARAMS = frozenset({"page_id", "title", "limit"})
_LINK_MENTION_PARAMS = frozenset({"page_id", "block_id", "start", "end", "revision", "expected_text"})
_LIMIT_MAX = LIMITS.notebook_graph_unlinked_limit_max
_SNIPPET_MAX = LIMITS.notebook_graph_unlinked_snippet_max
_SUMMARY_ITEM_CAP = LIMITS.notebook_graph_unlinked_summary_item_cap


def _error(code: str, detail: str) -> ValueError:
    from .notebook_graph import GraphError

    return GraphError(code, detail)


def code_spans(text: str) -> list[tuple[int, int]]:
    """Return sorted [start, end) ranges of fenced code blocks and inline code spans."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in ("`", "~"):
            run = 1
            while i + run < n and text[i + run] == ch:
                run += 1
            if run >= 3:
                fence = ch * run
                close = text.find(fence, i + run)
                if close == -1:
                    spans.append((i, n))
                    break
                end = close + run
                while end < n and text[end] == ch:
                    end += 1
                spans.append((i, end))
                i = end
                continue
            if ch == "`":
                search = i + run
                found_end = -1
                while search < n:
                    pos = text.find("`", search)
                    if pos == -1:
                        break
                    close_run = 1
                    while pos + close_run < n and text[pos + close_run] == "`":
                        close_run += 1
                    if close_run == run:
                        found_end = pos + close_run
                        break
                    search = pos + close_run
                if found_end != -1:
                    spans.append((i, found_end))
                    i = found_end
                    continue
            i += run
            continue
        i += 1
    return spans


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    left = r"(?<!\w)" if (phrase[0].isalnum() or phrase[0] == "_") else r"(?:^|(?<=[\s(\[{\"'/]))"
    right = (
        r"(?!\w)"
        if (phrase[-1].isalnum() or phrase[-1] == "_")
        else r"(?=$|[\s.,;:!?)\]}\"'/])"
    )
    return re.compile(left + re.escape(phrase) + right, re.IGNORECASE)


def _snippet(text: str, start: int, end: int) -> str:
    if len(text) <= _SNIPPET_MAX:
        return text
    window_start = max(0, start - 60)
    window_end = min(len(text), window_start + _SNIPPET_MAX)
    return text[window_start:window_end]


def _already_links_page(outgoing: tuple[Link, ...], page_id: str, needle_cf: str) -> bool:
    for link in outgoing:
        if link.kind != "page":
            continue
        if link.target is not None and link.target.page_id == page_id:
            return True
        if (
            link.token.startswith("[[")
            and link.token.endswith("]]")
            and link.token[2:-2].strip().casefold() == needle_cf
        ):
            return True
    return False


def _overlaps(start: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start < r_end and end > r_start for r_start, r_end in ranges)


def _resolve_target_page(
    pages: tuple[Page, ...], page_id: Any, title: Any
) -> Page:
    if page_id is None and title is None:
        raise _error("missing_target", "page_id or title is required")
    if page_id is not None:
        if not isinstance(page_id, str) or not page_id.strip() or len(page_id) > 256:
            raise _error("invalid_page_id", "page_id must be a non-empty string")
        page = next((item for item in pages if item.id == page_id), None)
        if page is None:
            raise _error("unknown_page", f"unknown page_id: {page_id}")
        if title is not None:
            if not isinstance(title, str) or not title.strip() or len(title) > 1024:
                raise _error("invalid_title", "title must be a non-empty string")
            if page.title.strip().casefold() != title.strip().casefold():
                raise _error("target_mismatch", "title does not match page_id")
        return page
    if not isinstance(title, str) or not title.strip() or len(title) > 1024:
        raise _error("invalid_title", "title must be a non-empty string")
    needle = title.strip().casefold()
    matches = [item for item in pages if item.title.strip().casefold() == needle]
    if not matches:
        raise _error("unknown_page", "no page matches title")
    if len(matches) > 1:
        raise _error("ambiguous_page_title", "multiple pages share title; specify page_id")
    return matches[0]


def discover_unlinked_mentions(
    project: NotebookProject, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Find bounded case-insensitive word-boundary unlinked mentions of a page."""
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise _error("invalid_params", "unlinked params must be an object")
    unknown = set(params) - _UNLINKED_PARAMS
    if unknown:
        raise _error("invalid_params", f"unexpected parameters: {sorted(unknown)}")
    limit = params.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= _LIMIT_MAX:
        raise _error("invalid_limit", f"limit must be an integer in 1..{_LIMIT_MAX}")

    snapshot = project.read()
    target = _resolve_target_page(snapshot.pages, params.get("page_id"), params.get("title"))
    phrase = target.title.strip()
    if not phrase:
        return {
            "page_id": target.id, "page_title": target.title, "revision": snapshot.revision,
            "count": 0, "truncated": False, "mentions": [],
        }

    links = NotebookLinks(snapshot)
    needle_cf = phrase.casefold()
    pattern = _phrase_pattern(phrase)
    mentions: list[dict[str, Any]] = []
    truncated = False

    for page in snapshot.pages:
        if page.id == target.id:
            continue
        for block in page.blocks:
            text = block.text
            if needle_cf not in text.casefold():
                continue
            outgoing = links.links_from(block.id)
            if outgoing and _already_links_page(outgoing, target.id, needle_cf):
                continue
            excluded = code_spans(text) if ("`" in text or "~" in text) else []
            if outgoing:
                excluded.extend((link.start, link.end) for link in outgoing)
            found: tuple[int, int] | None = None
            for match in pattern.finditer(text):
                start, end = match.start(), match.end()
                if excluded and _overlaps(start, end, excluded):
                    continue
                found = (start, end)
                break
            if found is None:
                continue
            if len(mentions) >= limit:
                truncated = True
                break
            start, end = found
            mentions.append({
                "block_id": block.id, "page_id": page.id, "page_title": page.title,
                "matched_text": text[start:end], "start": start, "end": end,
                "snippet": _snippet(text, start, end), "revision": snapshot.revision,
            })
        if truncated:
            break

    return {
        "page_id": target.id, "page_title": target.title, "revision": snapshot.revision,
        "count": len(mentions), "truncated": truncated, "mentions": mentions,
    }


def link_unlinked_mention(
    project: NotebookProject, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Promote one exact-offset unlinked mention into ``[[Page Title]]`` under revision fencing."""
    if not isinstance(params, dict):
        raise _error("invalid_params", "link_mention params must be an object")
    unknown = set(params) - _LINK_MENTION_PARAMS
    if unknown:
        raise _error("invalid_params", f"unexpected parameters: {sorted(unknown)}")
    for required in ("page_id", "block_id", "revision"):
        value = params.get(required)
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise _error("invalid_params", f"{required} must be a non-empty string")
    start = params.get("start")
    end = params.get("end")
    if type(start) is not int or type(end) is not int or start < 0 or end <= start:
        raise _error("invalid_params", "start and end must be integers with 0 <= start < end")
    expected_text = params.get("expected_text")
    if expected_text is not None and not isinstance(expected_text, str):
        raise _error("invalid_params", "expected_text must be a string")

    editor = OutlineEditor(project)
    snapshot = editor.snapshot
    if snapshot.revision != params["revision"]:
        raise _error("stale_mention", "project revision changed before promotion")

    target = next((p for p in snapshot.pages if p.id == params["page_id"]), None)
    if target is None:
        raise _error("unknown_page", f"unknown page_id: {params['page_id']}")

    source_page = None
    source_block = None
    for page in snapshot.pages:
        for block in page.blocks:
            if block.id == params["block_id"]:
                source_page = page
                source_block = block
                break
        if source_block is not None:
            break
    if source_page is None or source_block is None:
        raise _error("stale_mention", "source block no longer exists")
    if source_page.id == target.id:
        raise _error("invalid_mention", "cannot promote mention on target page itself")

    text = source_block.text
    phrase = target.title.strip()
    if not phrase or end > len(text):
        raise _error("stale_mention", "mention offset out of bounds")
    slice_text = text[start:end]
    if slice_text.casefold() != phrase.casefold():
        raise _error("stale_mention", "mention text at offset no longer matches target title")
    if expected_text is not None and slice_text != expected_text:
        raise _error("stale_mention", "mention text at offset changed")

    links = NotebookLinks(snapshot)
    outgoing = links.links_from(source_block.id)
    excluded = code_spans(text) if ("`" in text or "~" in text) else []
    if outgoing:
        excluded.extend((link.start, link.end) for link in outgoing)
    if excluded and _overlaps(start, end, excluded):
        raise _error("stale_mention", "mention offset overlaps existing link or code span")
    pattern = _phrase_pattern(phrase)
    if not any(m.start() == start and m.end() == end for m in pattern.finditer(text)):
        raise _error("stale_mention", "mention offset is not a word-boundary match")

    # The program writes the link. Its words stay whose they were.
    said = after_rewrite(editor.authoring.said(source_block), start, end, f"[[{target.title}]]")
    updated_block = with_authors(source_block, said)
    editor._replace_block(source_page, source_page.blocks.index(source_block), updated_block)
    return {
        "status": "linked", "page_id": target.id, "page_title": target.title,
        "source_page_id": source_page.id, "block_id": source_block.id,
        "previous_revision": snapshot.revision, "undo_revision": snapshot.revision,
        "revision": editor.snapshot.revision, "text": updated_block.text,
    }


def build_graph_summary(
    graph: dict[str, Any], *, project_id: str, project_title: str
) -> dict[str, Any]:
    """Return a deterministic, machine-path-free offline JSON summary of a graph view."""
    nodes = graph["nodes"]
    stats = graph["stats"]
    orphans = [
        {"id": n["id"], "kind": n["kind"], "title": n["title"]}
        for n in nodes if n.get("orphan")
    ]
    unbacked = [
        {"id": n["id"], "kind": n["kind"], "title": n["title"], "page_id": n["page_id"], "block_id": n["block_id"]}
        for n in nodes if n.get("unbacked")
    ]
    stale_items = [
        {"id": n["id"], "kind": n["kind"], "title": n["title"]}
        for n in nodes if n.get("stale")
    ]
    (orphans, orphans_left), (unbacked, unbacked_left), (stale_items, stale_left) = (
        first(rows, _SUMMARY_ITEM_CAP, part)
        for rows, part in ((orphans, Part.ORPHANS), (unbacked, Part.UNBACKED_CLAIMS), (stale_items, Part.STALE_ITEMS))
    )
    top_hubs = [
        {"id": n["id"], "kind": n["kind"], "title": n["title"], "degree": n["degree"]}
        for n in sorted(nodes, key=lambda item: (-item["degree"], item["id"]))
        if n["degree"] > 0
    ][:LIMITS.notebook_graph_hubs_shown]
    clusters = [
        {"kind": c["kind"], "label": c["label"], "node_count": c["node_count"],
         "stale_count": c["stale_count"], "open_obligations": c["open_obligations"]}
        for c in graph["clusters"]
    ]
    return {
        "schema": "synth.notebook-graph-summary.v1",
        "project_id": project_id, "project_title": project_title, "revision": stats["revision"],
        "totals": {
            "nodes": stats["node_count"], "edges": stats["edge_count"],
            "total_nodes": stats["total_nodes"], "total_edges": stats["total_edges"],
            "stale_nodes": stats["stale_nodes"], "stale_edges": stats["stale_edges"],
            "orphan_nodes": stats.get("orphan_nodes", 0),
            "unbacked_claims": stats.get("unbacked_claims", 0),
            "open_obligations": stats["open_obligations"],
        },
        "counts_by_kind": dict(stats["counts_by_kind"]),
        "counts_by_edge_kind": dict(stats["counts_by_edge_kind"]),
        "clusters": clusters, "orphans": orphans, "unbacked_claims": unbacked,
        "stale_items": stale_items, "top_hubs": top_hubs,
        "limited": [*stats["limited"], *limited_wire((orphans_left, unbacked_left, stale_left))],
        "files_complete": stats["files_complete"],
    }
