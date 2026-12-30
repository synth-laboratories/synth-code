"""Selection-grounded §6.1 research actions and §13 investigation history timeline."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import notebook_evidence_ui as evidence_ui
from . import notebook_experiment as experiment
from . import notebook_files as files
from . import notebook_paper as paper
from . import notebook_review as review
from . import notebook_threads as threads
from .limits import LIMITS
from .notebook_limited import Limited, Part, cut_text, first, last, limited_wire
from .notebook_links import NotebookLinks
from .notebook_navigation import SELECTION_COMMANDS, CommandGroup, SelectionCommand
from .notebook_outline import OutlineError, block_metadata
from .notebook_path_scrub import scrub_machine_paths
from .notebook_policy import (
    PolicyError,
    _directory_descriptor,
    _path_parts,
    _read_input,
)
from .notebook_project import (
    Block,
    NotebookProject,
    Page,
    ProjectError,
    ProjectSnapshot,
)
from .notebook_theory_source import TheoryError, declarations

__all__ = (
    "INVESTIGATION_HISTORY_SCHEMA", "MAX_CONTEXT_BYTES", "MAX_TIMELINE_ITEMS",
    "RESEARCH_ACTION_SCHEMA", "HistoryKind", "ResearchActionError",
    "handle", "investigation_history", "list_actions", "prepare_action", "scrub_machine_paths",
)

RESEARCH_ACTION_SCHEMA = "synth.notebook-research-action.v1"
INVESTIGATION_HISTORY_SCHEMA = "synth.notebook-investigation-history.v1"
MAX_TIMELINE_ITEMS, MAX_CONTEXT_BYTES, _MIN_CONTEXT_BYTES = 200, 32 * 1024, 512
_MAX_FILES, _MAX_SCAN_BYTES, _MAX_RECEIPTS, _MAX_RECEIPT_BYTES = 256, 8 * 1024 * 1024, 128, 2 * 1024 * 1024
_MAX_SUBTREE, _MAX_LINKED, _MAX_PREPARE_ITEMS, _MAX_EXCERPT = 32, 12, 48, 1200

_RESEARCH_SPECS = tuple(s for s in SELECTION_COMMANDS if s.group == CommandGroup.RESEARCH)
_RESEARCH_BY_ID: dict[str, SelectionCommand] = {s.id: s for s in _RESEARCH_SPECS}
_ACTIONS_FIELDS = frozenset({"project_id", "page_id", "block_id", "selected_text"})
_PREPARE_FIELDS = frozenset({"project_id", "action_id", "revision", "page_id", "block_id", "selected_text", "start", "max_bytes"})
_HISTORY_FIELDS = frozenset({"project_id", "page_id", "block_id", "question_id", "kinds", "limit"})
_EV_REF_RE = re.compile(r"(?<![a-zA-Z0-9_-])ev:([a-zA-Z0-9_-]{4,128})(?![a-zA-Z0-9_-])")
_CITE_RE = re.compile(r"\\cite[a-zA-Z*]*\s*(?:\[[^\]]*\]\s*)*\{([^}]{1,256})\}")
_CLAIM_LABEL_RE = re.compile(r"\\label\s*\{\s*(claim:[a-zA-Z0-9_-]{1,128})\s*\}")
_PREFIX_KIND_RE = re.compile(r"^\s*(?:🌐\s*)?(question|claim|conjecture|theorem|hypothesis|assumption)\s*[:\-]", re.IGNORECASE)


class ResearchActionError(ValueError):
    """Typed refusal for §6.1 research actions and §13 investigation history."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


class HistoryKind(StrEnum):
    QUESTION, CLAIM, ASSUMPTION = "question", "claim", "assumption"
    EXPERIMENT, LEAN, THREAD = "experiment", "lean", "thread"
    PROPOSAL, EVIDENCE, MANUSCRIPT = "proposal", "evidence", "manuscript"


_HISTORY_KIND_VALUES = frozenset(str(k) for k in HistoryKind)


def _safe_meta(block: Block) -> dict[str, Any]:
    try:
        return block_metadata(block)
    except OutlineError:
        return {}


def _iso_ts(value: Any) -> tuple[float, str]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ep = float(value) / 1000.0 if value > 1e11 else float(value)
        return (ep, datetime.fromtimestamp(ep, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")) if 0 < ep < 4.1e9 else (0.0, "")
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip())
            utc = (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt).astimezone(UTC)
            return utc.timestamp(), utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    return 0.0, ""


def _file_mtime(root: Path, rel_path: str) -> str:
    try:
        parts = _path_parts(rel_path)
        dfd = _directory_descriptor(root, parts[:-1])
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            try:
                info = os.fstat(fd)
                return _iso_ts(info.st_mtime)[1] if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else ""
            finally:
                os.close(fd)
        finally:
            os.close(dfd)
    except (PolicyError, OSError):
        return ""


def _check_access(project: NotebookProject, owner: Path, params: dict[str, Any]) -> ProjectSnapshot:
    root = project.root.resolve()
    if not owner.is_absolute() or owner.resolve() != owner or owner == root or owner.is_relative_to(root) or root.is_relative_to(owner):
        raise ResearchActionError("unsafe_owner", "invalid private owner directory")
    info = owner.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ResearchActionError("unsafe_owner", "owner permissions invalid")
    snapshot = project.read()
    if params.get("project_id") is not None and params["project_id"] != snapshot.project_id:
        raise ResearchActionError("wrong_project", "project_id mismatch")
    return snapshot


def _find_block(snapshot: ProjectSnapshot, block_id: str) -> tuple[Page, Block] | None:
    return next(((p, b) for p in snapshot.pages for b in p.blocks if b.id == block_id), None)


def _subtree(page: Page, root_id: str) -> list[Block]:
    children: dict[str, list[Block]] = {}
    for blk in page.blocks:
        if isinstance(parent := _safe_meta(blk).get("parent_id"), str):
            children.setdefault(parent, []).append(blk)
    out, stack, seen = [], list(reversed(children.get(root_id, ()))), {root_id}
    while stack:
        if (cur := stack.pop()).id not in seen:
            seen.add(cur.id)
            out.append(cur)
            stack.extend(reversed(children.get(cur.id, ())))
    return out


def _linked_blocks(snapshot: ProjectSnapshot, index: NotebookLinks, seed_ids: set[str], seed_pages: set[str]) -> list[tuple[Page, Block, str]]:
    found, seen, pmap = [], set(seed_ids), {b.id: p for p in snapshot.pages for b in p.blocks}
    edges = [(lnk.target.target_id if lnk.target else None, "outgoing") for bid in sorted(seed_ids) for lnk in index.links_from(bid)]
    edges += [(lnk.source.target_id, "backlink") for tid in sorted(seed_ids | seed_pages) for lnk in index.backlinks(tid)]
    for nid, rel in edges:
        if nid and nid in index.blocks and nid not in seen:
            seen.add(nid)
            found.append((pmap[nid], index.blocks[nid], rel))
    return found


def _decl_links(block: Block) -> list[tuple[str, str]]:
    links = _safe_meta(block).get("declaration_links")
    return [(i["file"], i["name"]) for i in links if isinstance(i, dict) and isinstance(i.get("file"), str) and isinstance(i.get("name"), str)] if isinstance(links, list) else []


def _read_receipts(owner: Path, project_id: str) -> list[dict[str, Any]]:
    records, dfd = [], os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in sorted(n for n in os.listdir(dfd) if n.startswith("theory-") and n.endswith(".json"))[:_MAX_RECEIPTS]:
            try:
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd), "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_size > _MAX_RECEIPT_BYTES:
                        continue
                    raw = stream.read(_MAX_RECEIPT_BYTES + 1)
                if len(raw) <= _MAX_RECEIPT_BYTES and isinstance(rec := json.loads(raw.decode("utf-8")), dict) and rec.get("preview", {}).get("project_id") == project_id:
                    records.append(rec)
            except (OSError, UnicodeDecodeError, ValueError):
                continue
    finally:
        os.close(dfd)
    return records


def _read_experiment_runs(owner: Path, project_id: str) -> list[dict[str, Any]]:
    database, dfd, fd = owner / "experiments.sqlite", os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW), -1
    try:
        try:
            fd = os.open("experiments.sqlite", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ResearchActionError("unsafe_experiment_store", "experiments database failed safety check") from exc
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ResearchActionError("unsafe_experiment_store", "experiments database failed safety check")
        with closing(
            sqlite3.connect(
                f"file:{quote(str(database), safe='/:')}?mode=ro",
                uri=True,
                timeout=LIMITS.notebook_database_wait_seconds,
            )
        ) as conn:
            post = os.lstat(database)
            if (post.st_dev, post.st_ino) != (info.st_dev, info.st_ino):
                raise ResearchActionError("unsafe_experiment_store", "experiments database changed during open")
            conn.row_factory = sqlite3.Row
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
                return []
            runs = []
            for row in conn.execute("SELECT action, metadata, elapsed FROM runs WHERE project=? ORDER BY rowid DESC LIMIT 64", (project_id,)):
                try:
                    meta = json.loads(row["metadata"])
                except (TypeError, ValueError):
                    meta = {}
                runs.append({"action_id": str(row["action"]), "elapsed": row["elapsed"], "metadata": meta if isinstance(meta, dict) else {}})
            return runs
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(dfd)


def _scan_files(project: NotebookProject, suffixes: frozenset[str], left: list[Limited | None]) -> list[tuple[str, bytes]]:
    loaded, budget = [], _MAX_SCAN_BYTES
    paths = [p for p in files.inventory(project)[0] if Path(p).suffix.lower() in suffixes]
    listed, cut = first(paths, _MAX_FILES, Part.PROJECT_FILES)
    left.append(cut)
    for index, rel_path in enumerate(listed):
        if budget <= 0:
            left[-1] = Limited(Part.PROJECT_FILES, index, len(paths))
            break
        try:
            data = _read_input(project.root, rel_path)
            budget -= len(data)
            loaded.append((rel_path, data))
        except (PolicyError, OSError):
            continue
    return loaded


def _lean_decls(project: NotebookProject, left: list[Limited | None]) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    for rel_path, data in _scan_files(project, frozenset({".lean"}), left):
        try:
            out.extend((rel_path, d) for d in declarations(rel_path, data))
        except TheoryError:
            continue
    return out


def _comparisons(project: NotebookProject, left: list[Limited | None]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for rel_path, data in _scan_files(project, frozenset({".json"}), left):
        if experiment.is_comparison(data):
            try:
                if isinstance(parsed := json.loads(data.decode("utf-8")), dict):
                    out.append((rel_path, parsed))
            except (UnicodeDecodeError, ValueError):
                continue
    return out


def _cand(cid: str, kind: str, label: str, target_id: str, content: str, jump: dict[str, Any]) -> dict[str, Any]:
    return {"id": cid, "kind": kind, "label": label, "target_id": target_id, "content": content, "jump_target": jump}


def list_actions(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """List the 5 §6.1 specialized selection-grounded research commands."""
    if params.keys() - _ACTIONS_FIELDS:
        raise ResearchActionError("invalid_params", "unexpected fields for research/actions")
    snapshot = _check_access(project, owner, params)
    bid, pid = params.get("block_id"), params.get("page_id")
    has_sel = bool((isinstance(bid, str) and _find_block(snapshot, bid)) or (isinstance(pid, str) and any(p.id == pid for p in snapshot.pages)) or snapshot.pages)
    actions = [{"action_id": s.id, "label": s.title, "summary": s.summary, "intent": str(s.intent), "prompt_template": s.prompt_template, "target_mode": "ask_preview"} for s in _RESEARCH_SPECS]
    return {"schema": RESEARCH_ACTION_SCHEMA, "project_id": snapshot.project_id, "revision": snapshot.revision, "network": False, "has_selection": has_sel, "actions": actions}


def _first_line(text: str, limit: int = 120) -> str:
    return next((p.strip() for p in text.splitlines() if p.strip()), "")[:limit]


def _pack_items(candidates: list[dict[str, Any]], budget: int, scrub: Any) -> tuple[list[dict[str, Any]], int, bool]:
    packed, used, truncated = [], 0, False
    for raw in candidates:
        if len(packed) >= _MAX_PREPARE_ITEMS or budget - used <= 0:
            truncated = True
            break
        label, content = cut_text(scrub(str(raw["label"])), LIMITS.notebook_row_chars), scrub(str(raw["content"]))
        if len(content) > _MAX_EXCERPT:
            content, truncated = content[:_MAX_EXCERPT].rstrip() + "…", True
        size, remaining = len(content.encode("utf-8")), budget - used
        if size > remaining:
            if not packed and remaining >= 64:
                content = content.encode("utf-8")[: max(32, remaining - 4)].decode("utf-8", "ignore").rstrip() + "…"
                size, truncated = len(content.encode("utf-8")), True
            else:
                truncated = True
                continue
        used += size
        packed.append({"id": str(raw["id"]), "kind": str(raw["kind"]), "label": label, "target_id": str(raw["target_id"]), "excerpt": content, "byte_count": size, "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(), "jump_target": raw["jump_target"]})
    return packed, used, truncated


def _resolve_prepare_scope(snapshot: ProjectSnapshot, params: dict[str, Any], scrub: Any, left: list[Limited | None]) -> tuple[dict[str, tuple[Page, Block]], set[str], dict[str, Any], list[dict[str, Any]]]:
    block_id, page_id, selected_text, start = params.get("block_id"), params.get("page_id"), params.get("selected_text"), params.get("start")
    for key, val in (("block_id", block_id), ("page_id", page_id)):
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise ResearchActionError(f"invalid_{key}", f"{key} must be non-empty")
    if not block_id and not page_id:
        raise ResearchActionError("missing_selection", "block_id or page_id is required")
    scope_blocks: dict[str, tuple[Page, Block]] = {}
    scope_pages: set[str] = set()
    cands: list[dict[str, Any]] = []
    if block_id:
        if (located := _find_block(snapshot, block_id)) is None:
            raise ResearchActionError("missing_block", block_id)
        page, block = located
        if page_id and page.id != page_id:
            raise ResearchActionError("selection_page_mismatch", "block not on page")
        scope_pages.add(page.id)
        scope_blocks[block.id] = (page, block)
        excerpt, span_start, span_end = block.text, 0, len(block.text)
        if selected_text is not None:
            if not isinstance(selected_text, str) or not selected_text:
                raise ResearchActionError("invalid_selection", "selected_text must be non-empty")
            if start is not None:
                if type(start) is not int or start < 0 or start + len(selected_text) > len(block.text) or block.text[start : start + len(selected_text)] != selected_text:
                    raise ResearchActionError("selection_mismatch", "selection range or text changed")
                span_start, span_end = start, start + len(selected_text)
            elif (pos := block.text.find(selected_text)) >= 0:
                span_start, span_end = pos, pos + len(selected_text)
            else:
                raise ResearchActionError("selection_mismatch", "selected_text not in block")
            excerpt = selected_text
        sel = {"kind": "block", "page_id": page.id, "block_id": block.id, "revision": snapshot.revision, "excerpt": cut_text(scrub(excerpt), LIMITS.notebook_research_selection_chars), "start": span_start, "end": span_end}
        cands.append(_cand(f"block:{block.id}", "selection", f"{page.title} · {_first_line(excerpt, 64) or block.id}", block.id, excerpt if excerpt == block.text else f"Selected: {excerpt}\nBlock: {block.text}", {"panel": "notebook", "page_id": page.id, "block_id": block.id}))
        children, cut = first(_subtree(page, block.id), _MAX_SUBTREE, Part.NOTES)
        left.append(cut)
        for child in children:
            scope_blocks[child.id] = (page, child)
            cands.append(_cand(f"subtree:{child.id}", "subtree", f"Subtree · {_first_line(child.text, 64) or child.id}", child.id, child.text, {"panel": "notebook", "page_id": page.id, "block_id": child.id}))
        return scope_blocks, scope_pages, sel, cands
    if selected_text is not None:
        raise ResearchActionError("invalid_selection", "selected_text requires block_id")
    if (page := next((p for p in snapshot.pages if p.id == page_id), None)) is None:
        raise ResearchActionError("missing_page", page_id)
    scope_pages.add(page.id)
    notes, cut = first(page.blocks, _MAX_SUBTREE, Part.NOTES)
    scope_blocks.update({b.id: (page, b) for b in notes})
    shown, shown_cut = first(page.blocks, LIMITS.notebook_research_page_blocks, Part.NOTES)
    left.append(shown_cut or cut)
    sel = {"kind": "page", "page_id": page.id, "block_id": None, "revision": snapshot.revision, "excerpt": cut_text(scrub(page.title), LIMITS.notebook_research_selection_chars), "start": 0, "end": len(page.title)}
    cands.append(_cand(f"page:{page.id}", "selection", f"Page · {page.title}", page.id, "\n".join([*(f"- {b.text}" for b in shown), *([shown_cut.sentence()] if shown_cut else [])]) or page.title, {"panel": "notebook", "page_id": page.id, "block_id": None}))
    return scope_blocks, scope_pages, sel, cands


def prepare_action(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Assemble bounded, scrubbed research context for a §6.1 action before Ask review."""
    if params.keys() - _PREPARE_FIELDS:
        raise ResearchActionError("invalid_params", "unexpected fields for research/prepare_action")
    snapshot = _check_access(project, owner, params)
    if not isinstance(action_id := params.get("action_id"), str) or action_id not in _RESEARCH_BY_ID:
        raise ResearchActionError("unknown_research_action", str(action_id or ""))
    spec = _RESEARCH_BY_ID[action_id]
    if (rev := params.get("revision")) is not None and (not isinstance(rev, str) or rev != snapshot.revision):
        raise ResearchActionError("stale_project_revision", "project changed before prepare")
    budget = params.get("max_bytes", MAX_CONTEXT_BYTES)
    if type(budget) is not int or not _MIN_CONTEXT_BYTES <= budget <= MAX_CONTEXT_BYTES:
        raise ResearchActionError("invalid_context_budget", "max_bytes out of range")

    scrub = lambda text: scrub_machine_paths(text, project_root=project.root, private_roots=(owner,))
    left: list[Limited | None] = []
    scope_blocks, scope_pages, sel, cands = _resolve_prepare_scope(snapshot, params, scrub, left)
    linked_lean: set[tuple[str, str]] = set()
    for bid, (pg, blk) in scope_blocks.items():
        meta, jump = _safe_meta(blk), {"panel": "notebook", "page_id": pg.id, "block_id": bid}
        linked_lean.update(_decl_links(blk))
        if isinstance(q := meta.get("question"), dict):
            parts = [f"Status: {q.get('status', 'open')}"]
            for key, title in (("assumptions", "Assumptions"), ("subquestions", "Subquestions"), ("contrary_evidence", "Contrary evidence"), ("change_conditions", "Change conditions")):
                if isinstance(vals := q.get(key), list) and vals:
                    kept, cut = first(vals, LIMITS.notebook_research_question_values, Part.VALUES)
                    left.append(cut)
                    parts.append(f"{title}: " + "; ".join(str(v) for v in kept) + (f" {cut.sentence()}" if cut else ""))
            cands.append(_cand(f"question:{bid}", "claim_metadata", f"Question · {_first_line(blk.text, 56)}", bid, "\n".join(parts), jump))
        if isinstance(notes := meta.get("proof_notes"), dict) and (filled := [f"{k}: {v}" for k, v in notes.items() if isinstance(v, str) and v.strip()]):
            cands.append(_cand(f"proof_notes:{bid}", "claim_metadata", f"Proof notes · {_first_line(blk.text, 56)}", bid, "\n".join(filled), jump))

    linked, cut = first(_linked_blocks(snapshot, NotebookLinks(snapshot), set(scope_blocks), scope_pages), _MAX_LINKED, Part.LINKED_NOTES)
    left.append(cut)
    for l_page, l_blk, rel in linked:
        scope_blocks[l_blk.id] = (l_page, l_blk)
        linked_lean.update(_decl_links(l_blk))
        cands.append(_cand(f"link:{l_blk.id}", "linked_claim", f"{'Backlink' if rel == 'backlink' else 'Linked'} · {l_page.title}", l_blk.id, l_blk.text, {"panel": "notebook", "page_id": l_page.id, "block_id": l_blk.id}))

    scoped_ids, corpus, ref_paths = set(scope_blocks), " ".join(b.text for _, b in scope_blocks.values()).casefold(), set()
    for pin in evidence_ui.evidence_rows(project):
        if pin.get("block_id") in scoped_ids or bool(set(pin.get("affected_blocks") or ()) & scoped_ids):
            if isinstance(pin.get("source_path"), str):
                ref_paths.add(pin["source_path"])
            cands.append(_cand(f"evidence:{pin['revision']}", "evidence", f"Evidence ({pin['status']}) · {pin.get('locator') or pin['evidence_id']}", pin["revision"], f"{pin.get('claim', '')} | {pin.get('method', '')} -> {pin.get('outcome', '')}", {"panel": "evidence", "revision": pin["revision"], "evidence_id": pin["evidence_id"], "block_id": pin.get("block_id")}))

    receipt_map: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in _read_receipts(owner, snapshot.project_id):
        tgt = rec.get("preview", {}).get("target", {})
        if (key := (str(tgt.get("file", "")), str(tgt.get("name", ""))))[0] and key[1]:
            receipt_map[key] = rec
            if rec.get("preview", {}).get("block_id") in scoped_ids:
                linked_lean.add(key)
    for rel_path, decl in _lean_decls(project, left):
        if (key := (rel_path, decl.name)) in linked_lean or rel_path in ref_paths or decl.name.casefold() in corpus or action_id == "formalize_in_lean":
            tag = f" [checked: {receipt_map[key].get('status', 'recorded')}]" if key in receipt_map else ""
            cands.append(_cand(f"lean:{rel_path}#{decl.name}", "lean_declaration", f"Lean · {decl.kind} {decl.name}{tag}", f"{rel_path}#{decl.name}", f"{rel_path}:{decl.line}\n{decl.statement}", {"panel": "theory", "file": rel_path, "name": decl.name, "line": decl.line}))
    for rel_path, parsed in _comparisons(project, left):
        if rel_path in ref_paths or rel_path.casefold() in corpus or action_id in {"design_experiment", "explain_result"}:
            title = str(parsed.get("title") or parsed.get("objective") or parsed.get("run_id") or rel_path)
            trials = parsed.get("trials") if isinstance(parsed.get("trials"), list) else parsed.get("candidate", {}).get("observations") if isinstance(parsed.get("candidate"), dict) and isinstance(parsed["candidate"].get("observations"), list) else []
            cands.append(_cand(f"experiment:{rel_path}", "experiment", f"Experiment · {title} ({len(trials)} trials)", rel_path, json.dumps({"path": rel_path, "title": title, "trial_count": len(trials), "trials": trials[:LIMITS.notebook_research_trials_shown]}, sort_keys=True), {"panel": "experiment", "comparison_path": rel_path}))
    for run in _read_experiment_runs(owner, snapshot.project_id):
        meta, code_path = run["metadata"], str(run["metadata"].get("code_path") or "")
        in_paths = {str(p.get("relative_path", "")) for p in meta.get("inputs", ()) if isinstance(p, dict)}
        if code_path in ref_paths or bool(in_paths & ref_paths) or (code_path and code_path.casefold() in corpus) or run["action_id"].casefold() in corpus or action_id in {"design_experiment", "explain_result"}:
            cands.append(_cand(f"run:{run['action_id']}", "experiment", f"Experiment run · {code_path or run['action_id']}", run["action_id"], json.dumps({"action_id": run["action_id"], "code_path": code_path, "parameters": meta.get("parameters"), "elapsed_seconds": run["elapsed"]}, sort_keys=True), {"panel": "experiment", "code_path": code_path, "action_id": run["action_id"]}))

    packed, total_bytes, truncated = _pack_items(cands, budget, scrub)
    if len(packed) < len(cands):
        left.append(Limited(Part.CONTEXT_ITEMS, len(packed), len(cands)))
    named, _ = first(packed, LIMITS.notebook_research_items_named, Part.CONTEXT_ITEMS)
    bullets = [f"- [{i['kind']}] {i['label']}" for i in named]
    if len(named) < len(packed):
        bullets.append(f"- and {len(packed) - len(named)} more, attached")
    sentences = [cut.sentence() for cut in dict.fromkeys(left) if cut is not None]
    parts = [spec.prompt_template, "", f"Selection ({sel['kind']} @ {snapshot.revision[:12]}): {sel['excerpt']}"] + (["Grounded local context:\n" + "\n".join(bullets)] if bullets else [])
    room = LIMITS.notebook_research_prompt_chars - sum(len(line) + 1 for line in sentences)
    prompt = "\n".join([cut_text(scrub("\n".join(parts)), room), *sentences])
    digest = hashlib.sha256(json.dumps({"action_id": spec.id, "project_id": snapshot.project_id, "revision": snapshot.revision, "selection": sel, "items": [i["content_sha256"] for i in packed]}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "schema": RESEARCH_ACTION_SCHEMA, "action_id": spec.id, "label": spec.title, "intent": str(spec.intent),
        "prompt": prompt, "prompt_template": spec.prompt_template, "context_items": packed,
        "context_bytes": total_bytes, "max_bytes": budget, "truncated": truncated or bool(sentences), "limited": limited_wire(left), "target_mode": "ask_preview",
        "requires_review": True, "network": False, "project_id": snapshot.project_id,
        "revision": snapshot.revision, "selection": sel, "prepare_digest": digest,
    }


def _block_history_kind(block: Block, meta: dict[str, Any]) -> HistoryKind | None:
    if isinstance(meta.get("question"), dict):
        return HistoryKind.QUESTION
    exp = str(meta.get("kind") or meta.get("block_type") or "").casefold()
    if exp in {"assumption", "question"}:
        return HistoryKind.ASSUMPTION if exp == "assumption" else HistoryKind.QUESTION
    if exp in {"claim", "conjecture", "theorem", "hypothesis"} or meta.get("proof_notes") or meta.get("declaration_links"):
        return HistoryKind.CLAIM
    if m := _PREFIX_KIND_RE.match(block.text):
        w = m.group(1).casefold()
        return HistoryKind.ASSUMPTION if w == "assumption" else HistoryKind.QUESTION if w == "question" else HistoryKind.CLAIM
    return None


def _thread_targets(project: NotebookProject, owner: Path, thread_id: str) -> tuple[set[str], str]:
    detail = threads.handle(project, owner, "get", {"thread_id": thread_id})
    sels = [detail.get("thread", {}).get("fork_selection"), *(t.get("selection") for t in detail.get("turns", ()))]
    targets = {s["target_id"] for s in sels if isinstance(s, dict) and s.get("kind") == "block" and isinstance(s.get("target_id"), str)}
    latest = max((c["completed_at"] for t in detail.get("turns", ()) for c in (t.get("citations") or ()) if isinstance(c, dict) and isinstance(c.get("completed_at"), str)), default="")
    return targets, latest


def investigation_history(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Build deterministic chronological timeline connecting all workspace research objects."""
    if params.keys() - _HISTORY_FIELDS:
        raise ResearchActionError("invalid_params", "unexpected fields for research/history")
    snapshot = _check_access(project, owner, params)
    limit = params.get("limit", MAX_TIMELINE_ITEMS)
    if type(limit) is not int or not 1 <= limit <= MAX_TIMELINE_ITEMS:
        raise ResearchActionError("invalid_limit", f"limit must be 1..{MAX_TIMELINE_ITEMS}")
    allowed_kinds: set[str] | None = None
    if (raw_kinds := params.get("kinds")) is not None:
        if not isinstance(raw_kinds, list) or not raw_kinds or any(not isinstance(k, str) or k not in _HISTORY_KIND_VALUES for k in raw_kinds):
            raise ResearchActionError("invalid_history_kind", "unsupported kind filter")
        allowed_kinds = set(raw_kinds)
    page_id, block_id, question_id = params.get("page_id"), params.get("block_id"), params.get("question_id")
    for key, val in (("page_id", page_id), ("block_id", block_id), ("question_id", question_id)):
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise ResearchActionError(f"invalid_{key}", f"{key} must be non-empty")
    scoped, scope_blocks, scope_pages = any(v is not None for v in (page_id, block_id, question_id)), set(), set()
    if page_id is not None:
        if (page := next((p for p in snapshot.pages if p.id == page_id), None)) is None:
            raise ResearchActionError("missing_page", page_id)
        scope_pages.add(page.id)
        scope_blocks.update(b.id for b in page.blocks)
    for seed, err in ((block_id, "missing_block"), (question_id, "missing_question")):
        if seed is not None:
            if (located := _find_block(snapshot, seed)) is None:
                raise ResearchActionError(err, seed)
            scope_pages.add(located[0].id)
            scope_blocks.update((located[1].id, *(c.id for c in _subtree(located[0], located[1].id))))
    if scoped:
        scope_blocks.update(b.id for _, b, _ in _linked_blocks(snapshot, NotebookLinks(snapshot), set(scope_blocks), scope_pages))
    scrub = lambda text: scrub_machine_paths(text, project_root=project.root, private_roots=(owner,))
    raw_entries: list[tuple[float, dict[str, Any]]] = []
    left: list[Limited | None] = []

    def add(kind: HistoryKind, eid: str, title: str, status: str, ts_raw: Any, jump: dict[str, Any]) -> None:
        if allowed_kinds is None or str(kind) in allowed_kinds:
            epoch, iso = _iso_ts(ts_raw)
            raw_entries.append((epoch, {"kind": str(kind), "id": eid, "title": cut_text(scrub(title), LIMITS.notebook_row_chars) or eid, "status": cut_text(str(status), LIMITS.notebook_label_chars), "timestamp": iso, "jump_target": jump}))

    texts, lean_refs, ev_ids, src_paths = [], set(), set(), set()
    for page in snapshot.pages:
        for blk in page.blocks:
            if scoped and blk.id not in scope_blocks:
                continue
            texts.append(blk.text)
            meta = _safe_meta(blk)
            lean_refs.update(_decl_links(blk))
            if (kind := _block_history_kind(blk, meta)) is None:
                continue
            q = meta.get("question") if isinstance(meta.get("question"), dict) else None
            ts = (q.get("promoted_at") or q.get("created_at")) if q else meta.get("created_at") or meta.get("roam_created_at_ms")
            jump = {"panel": "notebook", "page_id": page.id, "block_id": blk.id}
            add(kind, blk.id, _first_line(blk.text) or blk.id, str(q.get("status", "open")) if q else "recorded", ts, jump)
            stated, cut = first(q["assumptions"] if q and isinstance(q.get("assumptions"), list) else [], LIMITS.notebook_research_assumptions_max, Part.ASSUMPTIONS)
            left.append(cut)
            for idx, assumption in enumerate(stated):
                if isinstance(assumption, str) and assumption.strip():
                    add(HistoryKind.ASSUMPTION, f"{blk.id}#assumption-{idx}", assumption.strip(), "stated", ts, jump)

    corpus = " ".join(texts).casefold()
    for pin in evidence_ui.evidence_rows(project):
        if not scoped or pin.get("block_id") in scope_blocks or bool(set(pin.get("affected_blocks") or ()) & scope_blocks):
            ev_ids.add(str(pin["evidence_id"]))
            if isinstance(pin.get("source_path"), str):
                src_paths.add(pin["source_path"])
            add(HistoryKind.EVIDENCE, str(pin["revision"]), str(pin.get("claim") or pin.get("locator") or pin["evidence_id"]), str(pin.get("status", "current")), pin.get("created_at"), {"panel": "evidence", "revision": pin["revision"], "evidence_id": pin["evidence_id"], "block_id": pin.get("block_id")})

    for run in _read_experiment_runs(owner, snapshot.project_id):
        meta, code_path = run["metadata"], str(run["metadata"].get("code_path") or "")
        in_paths = {str(p.get("relative_path", "")) for p in meta.get("inputs", ()) if isinstance(p, dict)}
        if not scoped or code_path in src_paths or bool(in_paths & src_paths) or (code_path and code_path.casefold() in corpus) or run["action_id"].casefold() in corpus:
            add(HistoryKind.EXPERIMENT, f"run:{run['action_id']}", code_path or run["action_id"], "recorded" if run["elapsed"] is not None else "pending", _file_mtime(project.root, code_path) if code_path else "", {"panel": "experiment", "code_path": code_path, "action_id": run["action_id"]})
    for rel_path, parsed in _comparisons(project, left):
        if not scoped or rel_path in src_paths or rel_path.casefold() in corpus:
            title = str(parsed.get("title") or parsed.get("objective") or parsed.get("run_id") or rel_path)
            trials = parsed.get("trials") if isinstance(parsed.get("trials"), list) else parsed.get("candidate", {}).get("observations") if isinstance(parsed.get("candidate"), dict) and isinstance(parsed["candidate"].get("observations"), list) else []
            add(HistoryKind.EXPERIMENT, rel_path, title, f"{len(trials)} trials" if trials else "comparison", parsed.get("updated_at") or parsed.get("created_at") or _file_mtime(project.root, rel_path), {"panel": "experiment", "comparison_path": rel_path})

    seen_lean: set[tuple[str, str]] = set()
    for rec in _read_receipts(owner, snapshot.project_id):
        prv, tgt = rec.get("preview", {}), rec.get("preview", {}).get("target", {})
        t_file, t_name = str(tgt.get("file", "")), str(tgt.get("name", ""))
        if not scoped or prv.get("block_id") in scope_blocks or (t_file, t_name) in lean_refs or t_file in src_paths or (t_name and t_name.casefold() in corpus):
            seen_lean.add((t_file, t_name))
            add(HistoryKind.LEAN, f"receipt:{rec.get('receipt_id', t_name)}", f"{t_name} · {t_file}" if t_name else t_file, str(rec.get("status", "checked")), rec.get("created_at"), {"panel": "theory", "file": t_file, "name": t_name, "receipt_id": rec.get("receipt_id")})
    for rel_path, decl in _lean_decls(project, left):
        if (key := (rel_path, decl.name)) not in seen_lean and (not scoped or key in lean_refs or rel_path in src_paths or decl.name.casefold() in corpus):
            add(HistoryKind.LEAN, f"{rel_path}#{decl.name}", f"{decl.kind} {decl.name} · {rel_path}", "declared", _file_mtime(project.root, rel_path), {"panel": "theory", "file": rel_path, "name": decl.name, "line": decl.line})

    if os.path.lexists(owner / "notebook-threads.sqlite3"):
        recent, cut = last(threads.handle(project, owner, "list", {})["threads"], LIMITS.notebook_threads_read_max, Part.THREADS)
        left.append(cut)
        for thread in recent:
            targets, latest = _thread_targets(project, owner, thread["id"])
            if not scoped or bool(targets & scope_blocks):
                c = thread.get("turn_counts") or {}
                st = "paused" if thread.get("paused") else "working" if c.get("delivered") or c.get("claimed") else "queued" if c.get("queued") else "failed" if c.get("failed") else "branch" if thread.get("parent_id") else "active"
                add(HistoryKind.THREAD, thread["id"], str(thread["title"]), st, latest, {"panel": "thread", "thread_id": thread["id"]})

    if any(owner.glob("review-*.json")):
        for prop in review.ReviewStore(project, owner).list():
            tgts = {str(e.get("target", "")) for g in prop.get("groups", ()) for e in g.get("edits", ())}
            if not scoped or bool(tgts & (scope_blocks | scope_pages | src_paths)):
                states = {str(g.get("state", "pending")) for g in prop.get("groups", ())}
                st = "pending" if (not states or "pending" in states) else "accepted" if states == {"accepted"} else "rejected" if states == {"rejected"} else min(states)
                p_file = owner / f"review-{prop['id']}.json"
                p_info = p_file.lstat() if os.path.lexists(p_file) else None
                mtime = _iso_ts(p_info.st_mtime)[1] if p_info is not None and stat.S_ISREG(p_info.st_mode) else ""
                add(HistoryKind.PROPOSAL, prop["id"], f"{prop.get('author', 'Agent')} · {min(tgts) if tgts else prop['id']}", st, prop.get("created_at") or mtime, {"panel": "review", "proposal_id": prop["id"]})

    for rel_path, data in _scan_files(project, frozenset({".tex"}), left):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        mtime, emitted, in_src = _file_mtime(project.root, rel_path), 0, rel_path in src_paths
        for lineno, line in enumerate(text.splitlines(), start=1):
            if emitted >= 24:
                break
            jump = {"panel": "paper", "path": rel_path, "line": lineno}
            for rx, tag, st in ((_EV_REF_RE, "ev", "cited"), (_CITE_RE, "cite", "cited"), (_CLAIM_LABEL_RE, "lbl", "labeled")):
                for m in rx.finditer(line):
                    val = m.group(1).strip()
                    keep = (val in ev_ids or val.casefold() in corpus) if tag == "ev" else any(k.strip().casefold() in corpus for k in val.split(",")) if tag == "cite" else (val.casefold() in corpus or in_src)
                    if not scoped or keep:
                        lbl = f"ev:{val}" if tag == "ev" else f"\\cite{{{val}}}" if tag == "cite" else val
                        add(HistoryKind.MANUSCRIPT, f"{rel_path}#L{lineno}:{tag}:{val[:48]}", f"{lbl} · {rel_path}:{lineno}", st, mtime, jump)
                        emitted += 1
        if not scoped:
            try:
                sections, cut = first(list(paper.section_titles(data)), LIMITS.notebook_research_sections_max, Part.SECTIONS)
                left.append(cut)
                for lineno, sec in sections:
                    add(HistoryKind.MANUSCRIPT, f"{rel_path}#L{lineno}", f"{sec} · {rel_path}", "section", mtime, {"panel": "paper", "path": rel_path, "line": lineno})
            except paper.PaperError:
                pass

    raw_entries.sort(key=lambda pair: (-pair[0], pair[1]["kind"], pair[1]["id"]))
    entries = [entry for _, entry in raw_entries[:limit]]
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
    return {
        "schema": INVESTIGATION_HISTORY_SCHEMA, "project_id": snapshot.project_id, "revision": snapshot.revision, "network": False,
        "scope": {"page_id": page_id, "block_id": block_id, "question_id": question_id},
        "total_count": len(raw_entries), "truncated": len(raw_entries) > len(entries) or any(left), "limited": limited_wire(left), "counts_by_kind": counts, "entries": entries,
    }


def handle(project: NotebookProject, owner: Path, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """Dispatch research/* owner-private actions (strictly offline, fail closed)."""
    if not isinstance(params, dict):
        raise ResearchActionError("invalid_params", "expected parameter object")
    handlers = {"actions": list_actions, "prepare_action": prepare_action, "history": investigation_history}
    if action not in handlers:
        raise ResearchActionError("unknown_action", action)
    try:
        return handlers[action](project, owner, params)
    except ProjectError as exc:
        raise ResearchActionError(str(exc.code), str(exc)) from exc
