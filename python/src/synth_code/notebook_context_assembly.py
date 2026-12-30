"""Explicit context assembly inspector and provenance enforcement (§6.3)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import notebook_selection as selecting
from .limits import LIMITS
from .notebook_index_custody import PinReader
from .notebook_index_pins import view_pins
from .notebook_inline_threads import (
    InlineStatus,
    InlineThreadError,
    block_threads_for_page,
    inline_tasks,
)
from .notebook_limited import Limited, Part, cut_text, first, limited_wire
from .notebook_links import NotebookLinks
from .notebook_outline import block_metadata
from .notebook_policy import _read_input
from .notebook_prior_turns import prior_turns
from .notebook_project import Block, NotebookProject, Page, ProjectSnapshot
from .notebook_theory_source import TheoryError, declarations

__all__ = (
    "ASSEMBLY_SCHEMA",
    "ContextAssemblyError",
    "ContextItem",
    "ContextItemKind",
    "InlineStatus",
    "InlineThreadError",
    "attach_handoff_assembly",
    "block_threads_for_page",
    "build_agent_messages",
    "handle",
    "inline_tasks",
    "preview_context_assembly",
)

ASSEMBLY_SCHEMA = "synth.notebook-context-assembly.v1"
_MAX_LINKED_ITEMS = LIMITS.notebook_context_assembly_max_linked_items
_MAX_SUBTREE_BLOCKS = LIMITS.notebook_context_assembly_max_subtree_blocks
_EXCERPT_LIMIT = LIMITS.notebook_context_assembly_excerpt_limit
_SELECTION_FIELDS = frozenset(
    {
        "selected_ids",
        "excluded_ids",
        "assembly_digest",
        "experiment_context",
        "lean_context",
        "page_id",
        "block_id",
    }
)





class ContextAssemblyError(ValueError):
    """Typed refusal for explicit context assembly and send enforcement."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


class ContextItemKind(StrEnum):
    """Explicit §6.3 context categories surfaced in the assembly inspector."""

    CURRENT_BLOCK = "current_block"
    SELECTED_SUBTREE = "selected_subtree"
    CURRENT_PAGE = "current_page"
    LINKED_REFERENCES = "linked_references"
    EXPERIMENT_SELECTION = "experiment_selection"
    LEAN_DECLARATION = "lean_declaration"
    PRIOR_TURNS = "prior_turns"
    SOURCE_SELECTION = "source_selection"
    SCRATCH_SELECTION = "scratch_selection"
    THREAD_SELECTION = "thread_selection"
    INDEX_CITATION = "index_citation"


_CATEGORY_LABELS: dict[ContextItemKind, str] = {
    ContextItemKind.CURRENT_BLOCK: "Current block",
    ContextItemKind.SELECTED_SUBTREE: "Selected subtree",
    ContextItemKind.CURRENT_PAGE: "Current page",
    ContextItemKind.LINKED_REFERENCES: "Linked references",
    ContextItemKind.EXPERIMENT_SELECTION: "Experiment",
    ContextItemKind.LEAN_DECLARATION: "Lean declaration",
    ContextItemKind.PRIOR_TURNS: "Prior turns",
    ContextItemKind.SOURCE_SELECTION: "Source",
    ContextItemKind.SCRATCH_SELECTION: "Scratchpad",
    ContextItemKind.THREAD_SELECTION: "Quoted reply",
    ContextItemKind.INDEX_CITATION: "Synth Index citation",
}
_PRIMARY_EDIT_KINDS = frozenset({
    ContextItemKind.CURRENT_BLOCK,
    ContextItemKind.SOURCE_SELECTION,
    ContextItemKind.LEAN_DECLARATION,
    ContextItemKind.SCRATCH_SELECTION,
})
_PRIMARY_HANDOFF_KINDS = _PRIMARY_EDIT_KINDS | frozenset({
    ContextItemKind.EXPERIMENT_SELECTION,
    ContextItemKind.THREAD_SELECTION,
})


# A cut concerns the model only when it receives some of what was cut.
_CUT_KINDS = {
    Part.EARLIER_TURNS: ContextItemKind.PRIOR_TURNS,
    Part.LINKED_NOTES: ContextItemKind.LINKED_REFERENCES,
}


@dataclass(frozen=True, slots=True)
class ContextItem:
    """One inspectable, toggleable context item with exact digest and size telemetry."""

    id: str
    kind: ContextItemKind
    category: str
    label: str
    target_id: str
    revision: str
    content: str
    content_sha256: str
    byte_count: int
    token_estimate: int
    included: bool
    excerpt: str
    locator: dict[str, Any]
    turn_messages: tuple[dict[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.id or not self.id.strip():
            raise ValueError("invalid_context_item_id")
        if not isinstance(self.kind, ContextItemKind):
            raise TypeError("invalid_context_item_kind")
        if not self.label or not self.label.strip():
            raise ValueError("invalid_context_item_label")
        if not self.target_id or not self.target_id.strip():
            raise ValueError("invalid_context_item_target")
        if self.byte_count < 0 or self.token_estimate < 0:
            raise ValueError("invalid_context_item_size")

    def to_provenance(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": str(self.kind),
            "category": self.category,
            "label": self.label,
            "target_id": self.target_id,
            "revision": self.revision,
            "content_sha256": self.content_sha256,
            "byte_count": self.byte_count,
            "token_estimate": self.token_estimate,
            "locator": self.locator,
        }

    def to_wire(self) -> dict[str, Any]:
        return {**self.to_provenance(), "included": self.included, "excerpt": self.excerpt}


def _json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _make_item(
    item_id: str,
    kind: ContextItemKind,
    label: str,
    target_id: str,
    revision: str,
    content: str,
    *,
    included: bool,
    locator: dict[str, Any],
    turn_messages: tuple[dict[str, str], ...] = (),
) -> ContextItem:
    raw = content.encode("utf-8")
    byte_count = len(raw)
    token_estimate = 0 if byte_count == 0 else max(1, (byte_count + 3) // 4)
    return ContextItem(
        id=item_id,
        kind=kind,
        category=_CATEGORY_LABELS[kind],
        label=label,
        target_id=target_id,
        revision=revision,
        content=content,
        content_sha256=hashlib.sha256(raw).hexdigest(),
        byte_count=byte_count,
        token_estimate=token_estimate,
        included=included,
        excerpt=cut_text(" ".join(content.strip().split()), _EXCERPT_LIMIT),
        locator=locator,
        turn_messages=turn_messages,
    )


def _find_block(snapshot: ProjectSnapshot, block_id: str) -> tuple[Page | None, Block | None]:
    for page in snapshot.pages:
        for block in page.blocks:
            if block.id == block_id:
                return page, block
    return None, None


def _subtree_descendants(page: Page, root_block_id: str) -> list[tuple[int, Block]]:
    """Collect outline descendants of ``root_block_id`` in page order in O(B) time."""
    depths: dict[str, int] = {root_block_id: 0}
    descendants: list[tuple[int, Block]] = []
    seen_root = False
    for block in page.blocks:
        if block.id == root_block_id:
            seen_root = True
            continue
        if not seen_root:
            continue
        parent = block_metadata(block).get("parent_id")
        if isinstance(parent, str) and parent in depths:
            depth = depths[parent] + 1
            depths[block.id] = depth
            descendants.append((depth, block))
    return descendants


def _resolve_lean_attachment(
    project: NotebookProject, owner: Path, snapshot: ProjectSnapshot, raw: Any
) -> tuple[dict[str, Any], str]:
    if not isinstance(raw, dict):
        raise ContextAssemblyError("invalid_lean_context", "lean_context must be an object")
    if raw.get("kind") == "theorem" and "excerpt" in raw:
        sel = selecting.resolve_selection(project, owner, snapshot, raw)
        assert sel is not None
        return sel, sel["filters"]["sha256"]
    rel = raw.get("file") or raw.get("target_id")
    if not isinstance(rel, str) or not rel.strip() or any(p.startswith(".") for p in rel.split("/")):
        raise ContextAssemblyError("invalid_lean_context", "file required")
    data = _read_input(project.root, rel)
    sha = hashlib.sha256(data).hexdigest()
    if "sha256" in raw and raw["sha256"] != sha:
        raise ContextAssemblyError("stale_selection", "lean source changed")
    decl_name = raw.get("declaration")
    if decl_name is not None:
        if not isinstance(decl_name, str) or not decl_name.strip():
            raise ContextAssemblyError("invalid_lean_context", "declaration name invalid")
        try:
            decls = declarations(rel, data)
        except TheoryError as exc:
            raise ContextAssemblyError("invalid_lean_context", str(exc)) from exc
        found = next((d for d in decls if d.name == decl_name), None)
        if found is None:
            raise ContextAssemblyError("missing_declaration", decl_name)
        excerpt = found.statement
        filters: dict[str, Any] = {"sha256": sha, "declaration": found.name, "line": found.line}
    else:
        excerpt = data.decode("utf-8")
        filters = {"sha256": sha}
    return (
        {
            "kind": "theorem",
            "target_id": rel,
            "revision": snapshot.revision,
            "excerpt": excerpt,
            "filters": filters,
        },
        sha,
    )


def _experiment_item(selection: dict[str, Any], snapshot: ProjectSnapshot) -> ContextItem:
    kind, target, filters = selection["kind"], selection["target_id"], selection["filters"]
    exp_rev = filters.get("source_digest") or filters.get("output_digest") or snapshot.revision
    prefix = "Trial" if kind == "trial" else "Figure"
    pair = filters.get("pair")
    label = f"{prefix} · {target}" + (f" (pair {pair})" if pair else "")
    if kind == "trial" and "row_indices" in filters:
        label += f" ({len(filters['row_indices'])} selected)"
    return _make_item(
        f"experiment:{kind}:{target}", ContextItemKind.EXPERIMENT_SELECTION, label, target, exp_rev,
        selection["excerpt"], included=True, locator={"kind": kind, "target_id": target, "filters": filters},
    )


def _lean_item(selection: dict[str, Any], sha: str) -> ContextItem:
    target, filters = selection["target_id"], selection.get("filters") or {}
    decl = filters.get("declaration")
    return _make_item(
        f"lean:{target}#{decl}" if decl else f"lean:{target}", ContextItemKind.LEAN_DECLARATION,
        f"{decl} ({target})" if decl else target, target, sha, selecting.quoted(selection),
        included=True, locator={"kind": "theorem", "target_id": target, "filters": filters},
    )


def _primary_item(
    snapshot: ProjectSnapshot, selection: dict[str, Any], *, restricted: bool
) -> tuple[ContextItem | None, Page | None, Block | None]:
    kind, target = selection["kind"], selection["target_id"]
    if kind == "block":
        page, block = _find_block(snapshot, target)
        loc: dict[str, Any] = {
            "kind": "block", "target_id": target, "revision": snapshot.revision,
            "start": selection["start"], "end": selection["end"],
        }
        if page is not None and not restricted:
            loc["page_id"] = page.id
        if restricted:
            loc["lookup_grant"] = selection["filters"]["lookup_grant"]
        label = cut_text(selection["excerpt"].splitlines()[0], LIMITS.notebook_label_chars) or target
        return _make_item(
            f"current_block:{target}", ContextItemKind.CURRENT_BLOCK, label, target,
            snapshot.revision, selection["excerpt"], included=True, locator=loc,
        ), page, block
    if kind in ("trial", "plot"):
        return _experiment_item(selection, snapshot), None, None
    if kind == "theorem":
        return _lean_item(selection, selection["filters"]["sha256"]), None, None
    if kind == "source":
        sha = selection["filters"]["sha256"]
        loc = {"kind": "source", "target_id": target, "start": selection["start"], "end": selection["end"], "sha256": sha}
        return _make_item(
            f"source:{target}", ContextItemKind.SOURCE_SELECTION, target, target, sha,
            selection["excerpt"], included=True, locator=loc,
        ), None, None
    if kind == "scratch":
        return _make_item(
            f"scratch:{target}", ContextItemKind.SCRATCH_SELECTION, f"Scratchpad · {target[:12]}",
            target, selection["filters"]["revision"], selection["excerpt"], included=True,
            locator={"kind": "scratch", "target_id": target, "filters": selection["filters"]},
        ), None, None
    if kind == "view":
        return _make_item(
            f"view:{target}", ContextItemKind.EXPERIMENT_SELECTION, f"View · {target[:12]}",
            target, selection["filters"]["view_revision"], selection["excerpt"], included=True,
            locator={"kind": "view", "target_id": target, "filters": selection["filters"]},
        ), None, None
    if kind == "thread":
        turn_id = selection["filters"]["turn_id"]
        return _make_item(
            f"thread:{target}:{turn_id}", ContextItemKind.THREAD_SELECTION, f"Reply · {turn_id[:8]}",
            target, snapshot.revision, selection["excerpt"], included=True,
            locator={"kind": "thread", "target_id": target, "filters": selection["filters"]},
        ), None, None
    return None, None, None


def _linked_item(
    prefix: str, direction: str, target_id: str, page_id: str, block_id: str | None,
    label: str, body: str, revision: str,
) -> ContextItem:
    loc = {
        "kind": "linked_reference", "direction": direction, "target_id": target_id,
        "page_id": page_id, "block_id": block_id, "revision": revision,
    }
    return _make_item(
        f"{prefix}:{target_id}", ContextItemKind.LINKED_REFERENCES, label, target_id,
        revision, body, included=False, locator=loc,
    )


def _linked_items(
    snapshot: ProjectSnapshot, anchor_page: Page | None, anchor_block: Block | None
) -> tuple[Sequence[ContextItem], Limited | None]:
    links = NotebookLinks(snapshot)
    out: list[ContextItem] = []
    if anchor_block is not None:
        for link in links.links_from(anchor_block.id):
            resolved = links.resolve(link)
            if resolved is None or link.target is None or link.target.target_id == anchor_block.id:
                continue
            tid = link.target.target_id
            if isinstance(resolved, Block):
                tpage = links.pages.get(link.target.page_id)
                label, body = f"Link · {tpage.title if tpage else tid}", resolved.text
            else:
                label = f"Link · {resolved.title}"
                body = f"# {resolved.title}\n" + "\n".join(f"- {b.text}" for b in resolved.blocks)
            out.append(_linked_item(
                "linked_ref", "outgoing", tid, link.target.page_id, link.target.block_id,
                label, body, snapshot.revision,
            ))
    targets = [t for t in (anchor_block.id if anchor_block else None, anchor_page.id if anchor_page else None) if t]
    for target_id in targets:
        for link in links.backlinks(target_id):
            src_id = link.source.target_id
            if anchor_block is not None and src_id == anchor_block.id:
                continue
            src_block = links.blocks.get(src_id)
            if src_block is None:
                continue
            out.append(_linked_item(
                "backlink", "backlink", src_id, link.source.page_id, src_id,
                f"Backlink · {link.page_title or link.source.page_id}", src_block.text, snapshot.revision,
            ))
    return first(list({item.id: item for item in out}.values()), _MAX_LINKED_ITEMS, Part.LINKED_NOTES)


def _validate_id_list(value: Any, field: str) -> set[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ContextAssemblyError("invalid_context_selection", f"{field} must be strings")
    return set(value)


def _collect_outline_items(
    snapshot: ProjectSnapshot,
    anchor_page: Page | None,
    anchor_block: Block | None,
    params: dict[str, Any],
) -> tuple[list[ContextItem], Page | None, Block | None, Limited | None]:
    items: list[ContextItem] = []
    left: Limited | None = None
    if anchor_block is None and params.get("block_id") is not None:
        bid = params["block_id"]
        if not isinstance(bid, str) or not bid.strip():
            raise ContextAssemblyError("invalid_block_id", "block_id must be a string")
        anchor_page, anchor_block = _find_block(snapshot, bid)
        if anchor_block is None:
            raise ContextAssemblyError("missing_block", bid)
        loc = {
            "kind": "block",
            "target_id": anchor_block.id,
            "page_id": anchor_page.id if anchor_page else None,
            "revision": snapshot.revision,
        }
        items.append(_make_item(
            f"current_block:{anchor_block.id}", ContextItemKind.CURRENT_BLOCK,
            cut_text(anchor_block.text.splitlines()[0], LIMITS.notebook_label_chars) or anchor_block.id, anchor_block.id,
            snapshot.revision, anchor_block.text, included=True, locator=loc,
        ))
    if anchor_page is None and params.get("page_id") is not None:
        pid = params["page_id"]
        if not isinstance(pid, str) or not pid.strip():
            raise ContextAssemblyError("invalid_page_id", "page_id must be a string")
        anchor_page = next((p for p in snapshot.pages if p.id == pid), None)
        if anchor_page is None:
            raise ContextAssemblyError("missing_page", pid)
    if anchor_page is not None and anchor_block is not None:
        descendants = _subtree_descendants(anchor_page, anchor_block.id)
        if descendants:
            count = f"{len(descendants)} {'block' if len(descendants) == 1 else 'blocks'}"
            descendants, cut = first(descendants, _MAX_SUBTREE_BLOCKS, Part.NOTES)
            body = "\n".join(f"{'  ' * (d - 1)}- {b.text}" for d, b in descendants)
            if cut is not None:
                count, body = f"{cut.shown} of {count}", f"{body}\n{cut.sentence()}"
            loc = {
                "kind": "subtree", "root_block_id": anchor_block.id, "page_id": anchor_page.id,
                "block_ids": [b.id for _d, b in descendants], "revision": snapshot.revision,
            }
            items.append(_make_item(
                f"selected_subtree:{anchor_block.id}", ContextItemKind.SELECTED_SUBTREE,
                f"Subtree ({count})", anchor_block.id,
                snapshot.revision, body, included=False, locator=loc,
            ))
    if anchor_page is not None and anchor_page.blocks:
        count = len(anchor_page.blocks)
        page_text = f"# {anchor_page.title}\n" + "\n".join(f"- {b.text}" for b in anchor_page.blocks)
        loc = {
            "kind": "page", "page_id": anchor_page.id, "title": anchor_page.title,
            "block_count": count, "revision": snapshot.revision,
        }
        items.append(_make_item(
            f"current_page:{anchor_page.id}", ContextItemKind.CURRENT_PAGE,
            f"{anchor_page.title} ({count} {'block' if count == 1 else 'blocks'})", anchor_page.id,
            snapshot.revision, page_text, included=False, locator=loc,
        ))
    if anchor_block is not None or anchor_page is not None:
        linked, left = _linked_items(snapshot, anchor_page, anchor_block)
        items.extend(linked)
    return items, anchor_page, anchor_block, left


def _index_items(project: NotebookProject, block: Block, revision: str, account: PinReader) -> list[ContextItem]:
    """The Index citations pinned to the note. Never included on their own: the owner selects each one."""
    out = []
    for view in view_pins(project, account):
        if view.anchor_block_id != block.id:
            continue
        shown = view.excerpt or f"Text not included: {view.why or 'none was saved'}."
        heading = f"{view.title}\n" if view.title else ""
        # A receipt keeps the label for good, so the title of the source is text and not the label.
        out.append(_make_item(
            f"index_citation:{view.pin_id}", ContextItemKind.INDEX_CITATION,
            f"Index citation {view.contribution_id}", view.pin_id, revision,
            f"{heading}{shown}\nSource: {view.reference}", included=False,
            locator={"kind": "index_citation", "restricted": view.restricted, "withheld": view.withheld, "why": view.why},
        ))
    return out


def _assemble_items(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    *,
    frame: dict[str, Any] | None,
    selection: dict[str, Any] | None,
    params: dict[str, Any],
    index_account: PinReader,
) -> tuple[dict[str, Any], tuple[ContextItem, ...], tuple[Limited | None, ...]]:
    include_history = params.get("include_history", False)
    if type(include_history) is not bool:
        raise ContextAssemblyError("invalid_context_selection", "include_history must be boolean")
    selected_set = _validate_id_list(params.get("selected_ids"), "selected_ids")
    excluded_set = _validate_id_list(params.get("excluded_ids"), "excluded_ids")

    restricted = bool(selecting.lookup_grant(selection))
    candidates: list[ContextItem] = []
    seen_ids: set[str] = set()
    left: list[Limited | None] = []

    def add(item: ContextItem | None) -> None:
        if item is not None and item.id not in seen_ids:
            seen_ids.add(item.id)
            candidates.append(item)

    anchor_page: Page | None = None
    anchor_block: Block | None = None
    if selection is not None:
        primary, anchor_page, anchor_block = _primary_item(snapshot, selection, restricted=restricted)
        add(primary)

    if not restricted:
        outline_items, anchor_page, anchor_block, linked_left = _collect_outline_items(
            snapshot, anchor_page, anchor_block, params
        )
        left.append(linked_left)
        for item in outline_items:
            add(item)
        if anchor_block is not None:
            for item in _index_items(project, anchor_block, snapshot.revision, index_account):
                add(item)
        if params.get("experiment_context") is not None:
            raw_exp = params["experiment_context"]
            if not isinstance(raw_exp, dict) or raw_exp.get("kind") not in ("trial", "plot"):
                raise ContextAssemblyError("invalid_experiment_context", "trial or plot required")
            exp_sel = selecting.resolve_selection(project, owner, snapshot, raw_exp)
            assert exp_sel is not None
            add(_experiment_item(exp_sel, snapshot))
        if params.get("lean_context") is not None:
            lean_sel, lean_sha = _resolve_lean_attachment(
                project, owner, snapshot, params["lean_context"]
            )
            add(_lean_item(lean_sel, lean_sha))
        if frame is not None:
            turns, turns_left = prior_turns(project, owner, frame, index_account)
            left.append(turns_left)
            for turn in turns:
                first_line = cut_text(turn["instruction"].splitlines()[0], LIMITS.notebook_turn_label_chars)
                body = f"User: {turn['instruction']}\nAssistant: {turn['answer']}"
                loc = {
                    "kind": "prior_turn",
                    "thread_id": turn["thread_id"],
                    "turn_id": turn["id"],
                    "revision": turn["revision"],
                    "why": turn["why"],
                }
                msgs = (
                    {"role": "user", "content": turn["instruction"]},
                    {"role": "assistant", "content": turn["answer"]},
                )
                add(_make_item(
                    f"prior_turn:{turn['id']}", ContextItemKind.PRIOR_TURNS, f"Turn · {first_line}",
                    turn["id"], turn["revision"], body, included=include_history,
                    locator=loc, turn_messages=msgs,
                ))

    candidate_ids = {item.id for item in candidates}
    if selected_set is not None and (unknown := selected_set - candidate_ids):
        raise ContextAssemblyError("unknown_context_item", min(unknown))
    if excluded_set is not None and (unknown := excluded_set - candidate_ids):
        raise ContextAssemblyError("unknown_context_item", min(unknown))
    if selected_set is not None and excluded_set is not None and (overlap := selected_set & excluded_set):
        raise ContextAssemblyError("conflicting_context_selection", min(overlap))

    resolved = tuple(
        replace(
            item,
            included=(
                item.id in selected_set
                if selected_set is not None
                else (item.included and item.id not in excluded_set if excluded_set is not None else item.included)
            ),
        )
        for item in candidates
    )
    included = [item for item in resolved if item.included]
    excluded = [item for item in resolved if not item.included]
    provenance = [item.to_provenance() for item in included]
    digest = _digest(
        {"schema": ASSEMBLY_SCHEMA, "project_id": snapshot.project_id, "revision": snapshot.revision, "provenance": provenance}
    )
    payload = {
        "schema": ASSEMBLY_SCHEMA,
        "project_id": snapshot.project_id,
        "revision": snapshot.revision,
        "thread_id": frame["thread"]["id"] if frame is not None else None,
        "items": [item.to_wire() for item in resolved],
        "included_ids": [item.id for item in included],
        "excluded_ids": [item.id for item in excluded],
        "total_items": len(resolved),
        "included_count": len(included),
        "included_bytes": sum(item.byte_count for item in included),
        "included_tokens": sum(item.token_estimate for item in included),
        "candidate_bytes": sum(item.byte_count for item in resolved),
        "candidate_tokens": sum(item.token_estimate for item in resolved),
        "assembly_digest": digest,
        "provenance": provenance,
        "limited": limited_wire(left),
    }
    return payload, resolved, tuple(dict.fromkeys(left))


def preview_context_assembly(
    project: NotebookProject, owner: Path, params: dict[str, Any], *, index_account: PinReader = None
) -> dict[str, Any]:
    """Preview every toggleable context item with exact byte/token estimates and provenance.

    Without ``index_account``, the signed-in Synth account, a pinned citation gives its reference and no text.
    """
    if not isinstance(params, dict):
        raise ContextAssemblyError("invalid_context_selection", "params must be an object")
    snapshot = project.read()
    frame = None
    thread_id = params.get("thread_id")
    if thread_id is not None and thread_id != "":
        if not isinstance(thread_id, str):
            raise ContextAssemblyError("invalid_thread_id", "thread_id must be a string")
        frame = selecting.thread_frame(project, owner, thread_id)
    raw_context = params.get("context")
    selection = (
        selecting.resolve_selection(project, owner, snapshot, raw_context) if raw_context is not None else None
    )
    payload, _, _ = _assemble_items(
        project, owner, snapshot, frame=frame, selection=selection, params=params, index_account=index_account
    )
    return payload


def _verify_selection_spec(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise ContextAssemblyError("invalid_context_selection", "context_selection must be object")
    if extra := set(spec) - _SELECTION_FIELDS:
        raise ContextAssemblyError("invalid_context_selection", min(extra))
    return spec


def _summary_dict(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: payload[key]
        for key in (
            "schema",
            "assembly_digest",
            "included_ids",
            "excluded_ids",
            "included_bytes",
            "included_tokens",
            "provenance",
            "limited",
        )
    }


def build_agent_messages(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    *,
    frame: dict[str, Any],
    selection: dict[str, Any] | None,
    system: str,
    instruction: str,
    intent: str,
    include_history: bool,
    context_selection: dict[str, Any],
    index_account: PinReader = None,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Assemble exact model messages strictly from included context items — zero hidden context."""
    spec = _verify_selection_spec(context_selection)
    payload, items, left = _assemble_items(
        project,
        owner,
        snapshot,
        frame=frame,
        selection=selection,
        params={**spec, "include_history": include_history},
        index_account=index_account,
    )
    expected_digest = spec.get("assembly_digest")
    if expected_digest is not None and expected_digest != payload["assembly_digest"]:
        raise ContextAssemblyError("stale_context_assembly", "context assembly changed")

    included_ids = set(payload["included_ids"])
    if selection is not None and intent in ("edit", "scratch"):
        primary_id = next(
            (
                item.id
                for item in items
                if item.target_id == selection["target_id"] and item.kind in _PRIMARY_EDIT_KINDS
            ),
            None,
        )
        if primary_id is not None and primary_id not in included_ids:
            raise ContextAssemblyError(
                "selection_required_for_" + intent, "primary target cannot be excluded"
            )

    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    body_sections: list[str] = [instruction]
    sent = {item.kind for item in items if item.included}
    said = [cut.sentence() for cut in left if cut is not None and _CUT_KINDS[cut.part] in sent]
    messages[0]["content"] = "\n".join([system, *said])
    for item in items:
        if not item.included:
            continue
        if item.kind is ContextItemKind.PRIOR_TURNS:
            messages.extend(item.turn_messages)
        else:
            body_sections.append(f"[{item.category}: {item.label}]\n{item.content}")
    messages.append({"role": "user", "content": "\n\n".join(body_sections)})
    return messages, _summary_dict(payload)


def attach_handoff_assembly(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    *,
    thread_id: str | None,
    selection: dict[str, Any] | None,
    context_selection: dict[str, Any],
    index_account: PinReader = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    """Resolve and verify toggled context items for live-agent handoff."""
    spec = _verify_selection_spec(context_selection)
    frame = (
        selecting.thread_frame(project, owner, thread_id)
        if thread_id is not None
        else None
    )
    payload, items, _ = _assemble_items(
        project, owner, snapshot, frame=frame, selection=selection, params=spec, index_account=index_account
    )
    expected_digest = spec.get("assembly_digest")
    if expected_digest is not None and expected_digest != payload["assembly_digest"]:
        raise ContextAssemblyError("stale_context_assembly", "context assembly changed")

    included_items = [
        {**item.to_provenance(), "content": item.content} for item in items if item.included
    ]
    primary_included = True
    if selection is not None:
        primary_item = next(
            (
                item
                for item in items
                if item.target_id == selection["target_id"] and item.kind in _PRIMARY_HANDOFF_KINDS
            ),
            None,
        )
        if primary_item is not None:
            primary_included = primary_item.included
    return included_items, _summary_dict(payload), primary_included


def handle(
    project: NotebookProject, owner: Path, action: str, params: dict[str, Any], *, index_account: PinReader = None
) -> dict[str, Any]:
    """Gateway dispatcher for ``context/*`` studio RPC actions."""
    if not isinstance(params, dict):
        raise ContextAssemblyError("invalid_request", "params must be an object")
    if action == "block_threads":
        return block_threads_for_page(project, owner, params.get("page_id", ""))
    if action == "preview":
        return preview_context_assembly(project, owner, params, index_account=index_account)
    raise ContextAssemblyError("unknown_context_action", action)
