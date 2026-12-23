"""Structured proof obligations and assumption-edit staleness cascade preview (§8)."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from synth_code.notebook_evidence import EvidenceStore
from synth_code.notebook_outline import block_metadata
from synth_code.notebook_project import NotebookProject, ProjectSnapshot
from synth_code.notebook_theory_epistemic import source_freshness
from synth_code.notebook_theory_source import TheoryError

from .limits import LIMITS
from .notebook_limited import cut_text

__all__ = ["cascade_preview", "collect_obligations"]

_MAX_TEX_FILES = LIMITS.notebook_theory_cascade_max_tex_files
_NAME = r"[A-Za-z_][A-Za-z_0-9']*(?:\.[A-Za-z_][A-Za-z_0-9']*)*"
_WORD_RE = re.compile(r"[^\W\d][\w'!?]*(?:\.[^\W\d][\w'!?]*)*")
_OPEN_OBL_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:□|\[\s*\])\s*(.+?)\s*$")
_DONE_OBL_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:☑|✓|\[[xX]\])\s*(.+?)\s*$")
_EV_TAG_RE = re.compile(
    r"(?:%[ \t]*synth-evidence:[ \t]*|(?<![A-Za-z0-9_.-])ev:)([A-Za-z0-9_-]{1,128})"
)
_LEAN_REF_RE = re.compile(rf"(?<![A-Za-z0-9_.-])lean:({_NAME})")
_FE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(FE\d+\.[A-Za-z_][A-Za-z_0-9']*(?:\.[A-Za-z_][A-Za-z_0-9']*)*)"
)


@dataclass(frozen=True, slots=True)
class TexRead:
    """Which manuscripts the preview could not read, and whether it saw every one."""

    unread: tuple[str, ...]
    complete: bool


def _parse_obligation_lines(raw_text: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        done_m = _DONE_OBL_RE.match(stripped)
        if done_m:
            items.append(("resolved", done_m.group(1).strip()))
            continue
        open_m = _OPEN_OBL_RE.match(stripped)
        if open_m:
            items.append(("open", open_m.group(1).strip()))
            continue
        items.append(("open", stripped))
    return items


def _named_open(label: str, links: list[Any], graph: dict[str, Any]) -> dict[str, Any] | None:
    """The declaration a ticked line names that the Lean source still leaves open. The source decides."""
    words = set(_WORD_RE.findall(label))
    linked = {(link.get("file"), link.get("name")) for link in links if isinstance(link, dict)}
    for node in graph["declarations"]:
        named = node["name"] in words or node["short_name"] in words and (node["file"], node["name"]) in linked
        if named and node["proof_state"] in ("open", "rests_on_open"):
            return node
    return None


def _latest_receipt_for(
    records: list[dict[str, Any]], *, file: str, name: str, block_id: str | None
) -> dict[str, Any] | None:
    matched = [
        rec
        for rec in records
        if rec["preview"]["target"]["file"] == file
        and rec["preview"]["target"]["name"] == name
        and (block_id is None or rec["preview"]["block_id"] == block_id)
    ]
    return max(matched, key=lambda r: str(r.get("created_at") or "")) if matched else None


def _obligation_id(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]


def _make_item(
    *,
    item_id: str,
    kind: str,
    status: str,
    label: str,
    block_id: str | None,
    page_id: str | None,
    claim_excerpt: str,
    declaration: str | None,
    file: str | None,
    line: int | None,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "kind": kind,
        "status": status,
        "label": label,
        "block_id": block_id,
        "page_id": page_id,
        "claim_excerpt": claim_excerpt,
        "declaration": declaration,
        "file": file,
        "line": line,
    }


def _holes(declaration: dict[str, Any] | None, graph: dict[str, Any]) -> list[dict[str, Any]]:
    """The unfinished declarations a linked one needs: itself, and every lemma it goes through."""
    if declaration is None:
        return []
    named = {item["name"]: item for item in graph["declarations"]}
    waiting, reached = [declaration], {declaration["name"]: declaration}
    while waiting:
        for name in waiting.pop()["depends_on"]:
            if name in named and name not in reached:
                reached[name] = named[name]
                waiting.append(named[name])
    return [item for item in reached.values() if item["sorry_lines"]]


def collect_obligations(
    project: NotebookProject,
    owner: Path,
    receipts: list[dict[str, Any]],
    *,
    graph: dict[str, Any],
    block_id: str | None = None,
) -> dict[str, Any]:
    """Track remaining proof/correspondence/sorry obligations without auto-closing conjectures."""
    _ = owner
    snapshot = project.read()
    decl_by_key = {(d["file"], d["name"]): d for d in graph["declarations"]}
    source_cache: dict[str, str | None] = {}
    items: list[dict[str, Any]] = []
    conjecture_states: list[dict[str, Any]] = []
    linked_sorry_keys: set[tuple[str, int, str]] = set()

    for page in snapshot.pages:
        for block in page.blocks:
            if block_id is not None and block.id != block_id:
                continue
            meta = block_metadata(block)
            question = meta.get("question") if isinstance(meta.get("question"), dict) else None
            notes = meta.get("proof_notes") if isinstance(meta.get("proof_notes"), dict) else {}
            raw_links = meta.get("declaration_links")
            links = raw_links if isinstance(raw_links, list) else []
            raw_obls = notes.get("obligations", "")
            raw_obls = raw_obls if isinstance(raw_obls, str) else ""
            if question is None and not links and not raw_obls.strip():
                continue

            primary = links[0] if links and isinstance(links[0], dict) else None
            excerpt = cut_text(block.text.strip().splitlines()[0], LIMITS.notebook_title_chars) if block.text.strip() else ""
            block_open = 0
            checked_decls = 0
            block_holes: set[tuple[str, int, str]] = set()

            for idx, (obl_status, label) in enumerate(_parse_obligation_lines(raw_obls)):
                still_open = _named_open(label, links, graph) if obl_status == "resolved" else None
                if still_open is not None:
                    obl_status = "open"
                if obl_status == "open":
                    block_open += 1
                items.append(
                    _make_item(
                        item_id=_obligation_id("note", block.id, str(idx), label),
                        kind="proof_notes",
                        status=obl_status,
                        label=label,
                        block_id=block.id,
                        page_id=page.id,
                        claim_excerpt=excerpt,
                        declaration=still_open["name"] if still_open else primary.get("name") if primary else None,
                        file=still_open["file"] if still_open else primary.get("file") if primary else None,
                        line=still_open["line"] if still_open else primary.get("line") if primary else None,
                    )
                )

            for link in links:
                if not isinstance(link, dict):
                    continue
                lfile, lname = link.get("file"), link.get("name")
                if not isinstance(lfile, str) or not isinstance(lname, str):
                    continue
                live_decl = decl_by_key.get((lfile, lname))
                line_no = live_decl["line"] if live_decl else link.get("line")

                for hole in _holes(live_decl, graph):
                    for sline in hole["sorry_lines"]:
                        key = (hole["file"], sline, hole["name"])
                        if key in block_holes:
                            continue
                        block_holes.add(key)
                        block_open += 1
                        items.append(
                            _make_item(
                                item_id=_obligation_id("sorry", block.id, hole["file"], str(sline), hole["name"]),
                                kind="sorry_placeholder",
                                status="open",
                                label=f"sorry in {hole['name']}",
                                block_id=block.id,
                                page_id=page.id,
                                claim_excerpt=excerpt,
                                declaration=hole["name"],
                                file=hole["file"],
                                line=sline,
                            )
                        )

                latest = _latest_receipt_for(receipts, file=lfile, name=lname, block_id=block.id)
                if latest is None:
                    continue
                if latest.get("status") == "checked":
                    checked_decls += 1
                src_state, changed, _, missing = source_freshness(
                    project, latest["preview"]["source_digests"], lfile, source_cache
                )
                proj_changed = latest["preview"]["project_revision"] != snapshot.revision
                if src_state != "current" or changed or missing or proj_changed:
                    block_open += 1
                    items.append(
                        _make_item(
                            item_id=_obligation_id("stale", block.id, latest["receipt_id"]),
                            kind="stale_receipt",
                            status="open",
                            label=f"Check {lname} again",
                            block_id=block.id,
                            page_id=page.id,
                            claim_excerpt=excerpt,
                            declaration=lname,
                            file=lfile,
                            line=line_no,
                        )
                    )
                review = latest.get("review") if isinstance(latest.get("review"), dict) else None
                judgment = review.get("correspondence") if review else None
                if latest.get("status") == "checked" and judgment != "agrees":
                    block_open += 1
                    lbl = (
                        f"Correspondence review ({judgment}) · {lname}"
                        if judgment
                        else f"Correspondence review pending · {lname}"
                    )
                    items.append(
                        _make_item(
                            item_id=_obligation_id("corr", block.id, latest["receipt_id"]),
                            kind="correspondence_pending",
                            status="open",
                            label=lbl,
                            block_id=block.id,
                            page_id=page.id,
                            claim_excerpt=excerpt,
                            declaration=lname,
                            file=lfile,
                            line=line_no,
                        )
                    )

            linked_sorry_keys |= block_holes
            q_status = (
                question["status"]
                if question is not None and isinstance(question.get("status"), str)
                else "open"
            )
            conjecture_states.append(
                {
                    "block_id": block.id,
                    "page_id": page.id,
                    "claim_excerpt": excerpt,
                    "question_status": q_status,
                    "open": q_status != "closed",
                    "checked_declarations_count": checked_decls,
                    "open_obligations_count": block_open,
                    "auto_closed_by_lean": False,
                }
            )

    if block_id is None:
        for loc in graph.get("sorry_locations", []):
            key = (loc["file"], loc["line"], loc["declaration"])
            if key in linked_sorry_keys:
                continue
            items.append(
                _make_item(
                    item_id=_obligation_id("sorry-proj", loc["file"], str(loc["line"]), str(loc["declaration"])),
                    kind="sorry_placeholder",
                    status="open",
                    label=f"sorry in {loc['declaration'] or loc['file']}",
                    block_id=None,
                    page_id=None,
                    claim_excerpt="",
                    declaration=loc["declaration"],
                    file=loc["file"],
                    line=loc["line"],
                )
            )

    by_kind = {
        "proof_notes": 0,
        "sorry_placeholder": 0,
        "correspondence_pending": 0,
        "stale_receipt": 0,
    }
    open_count = 0
    resolved_count = 0
    for item in items:
        if item["status"] == "open":
            open_count += 1
            by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
        else:
            resolved_count += 1

    return {
        "items": items,
        "conjecture_states": conjecture_states,
        "counts": {
            "total": len(items),
            "open": open_count,
            "resolved": resolved_count,
            "by_kind": by_kind,
        },
    }


def _find_block(snapshot: ProjectSnapshot, block_id: str):
    for page in snapshot.pages:
        for block in page.blocks:
            if block.id == block_id:
                return page, block
    return None, None


def _scan_tex_impacts(
    project: NotebookProject,
    *,
    walk_files,
    safe_read_text,
    affected_decls: set[str],
    affected_files: set[str],
    affected_receipt_ids: set[str],
    block_id: str | None,
) -> tuple[list[dict[str, Any]], TexRead]:
    pins = EvidenceStore(project).pins()
    affected_ev_ids: set[str] = set()
    ev_reasons: dict[str, str] = {}
    for pin in pins:
        if pin.withdrawn:
            continue
        pin_input_paths = {path for path, _ in pin.inputs}
        if block_id is not None and pin.block_id == block_id:
            affected_ev_ids.add(pin.evidence_id)
            ev_reasons[pin.evidence_id] = "block_evidence"
        elif pin.run_id and pin.run_id in affected_receipt_ids:
            affected_ev_ids.add(pin.evidence_id)
            ev_reasons[pin.evidence_id] = "formal_receipt_evidence"
        elif pin.source_path in affected_files or (pin_input_paths & affected_files):
            affected_ev_ids.add(pin.evidence_id)
            ev_reasons[pin.evidence_id] = "lean_source_evidence"

    walked = walk_files(project.root, ".tex", max_files=_MAX_TEX_FILES)
    unread: list[str] = []
    impacts: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()

    def record(rel: str, lineno: int, kind: str, match: str, reason: str, line_text: str) -> None:
        key = (rel, lineno, match)
        if key not in seen:
            seen.add(key)
            impacts.append(
                {
                    "file": rel,
                    "line": lineno,
                    "kind": kind,
                    "match": match,
                    "reason": reason,
                    "excerpt": cut_text(line_text.strip(), LIMITS.notebook_row_chars),
                }
            )

    for rel_path in walked.files:
        loaded = safe_read_text(project.root, rel_path)
        if loaded is None:
            unread.append(rel_path)
            continue
        text, _ = loaded
        for lineno, line_text in enumerate(text.splitlines(), start=1):
            for m in _EV_TAG_RE.finditer(line_text):
                ev_id = m.group(1)
                if ev_id in affected_ev_ids:
                    record(rel_path, lineno, "evidence_ref", ev_id, ev_reasons[ev_id], line_text)
            for pattern, kind in ((_LEAN_REF_RE, "lean_ref"), (_FE_REF_RE, "formal_claim_ref")):
                for m in pattern.finditer(line_text):
                    decl_ref = m.group(1)
                    if decl_ref in affected_decls:
                        record(rel_path, lineno, kind, decl_ref, "affected_declaration", line_text)
            for decl_name in sorted(affected_decls):
                if "." not in decl_name or decl_name not in line_text:
                    continue
                if re.search(
                    rf"(?<![A-Za-z0-9_.-]){re.escape(decl_name)}(?![A-Za-z0-9_.-])", line_text
                ):
                    record(
                        rel_path,
                        lineno,
                        "declaration_mention",
                        decl_name,
                        "affected_declaration",
                        line_text,
                    )
    impacts.sort(key=lambda item: (item["file"], item["line"], item["match"]))
    return impacts, TexRead(tuple(unread), walked.complete)


def cascade_preview(
    project: NotebookProject,
    owner: Path,
    receipts: list[dict[str, Any]],
    params: dict[str, Any],
    *,
    graph: dict[str, Any],
    transitive_fn,
    walk_files,
    safe_read_text,
) -> dict[str, Any]:
    """Compute transitive blast radius before saving an assumption or Lean edit."""
    _ = owner
    block_id = params.get("block_id")
    decl_name = params.get("declaration")
    file_path = params.get("file")
    for key, val in (("block_id", block_id), ("declaration", decl_name), ("file", file_path)):
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise TheoryError(f"invalid {key}")
    if block_id is None and decl_name is None and file_path is None:
        raise TheoryError("cascade_preview requires block_id, declaration, or file")

    snapshot = project.read()
    by_name = {d["name"]: d for d in graph["declarations"]}
    direct_seeds: set[str] = set()
    direct_files: set[str] = set()

    if block_id is not None:
        _, block = _find_block(snapshot, block_id)
        if block is None:
            raise TheoryError("unknown conjecture block")
        meta = block_metadata(block)
        raw_links = meta.get("declaration_links")
        for link in raw_links if isinstance(raw_links, list) else []:
            if isinstance(link, dict) and isinstance(link.get("name"), str):
                if link["name"] in by_name:
                    direct_seeds.add(link["name"])
                if isinstance(link.get("file"), str):
                    direct_files.add(link["file"])
        for rec in receipts:
            if rec["preview"].get("block_id") == block_id:
                tname = rec["preview"]["target"]["name"]
                tfile = rec["preview"]["target"]["file"]
                if tname in by_name:
                    direct_seeds.add(tname)
                direct_files.add(tfile)

    if decl_name is not None:
        matches = [
            d
            for d in graph["declarations"]
            if d["name"] == decl_name and (file_path is None or d["file"] == file_path)
        ]
        if not matches:
            raise TheoryError("missing declaration")
        for match in matches:
            direct_seeds.add(match["name"])
            direct_files.add(match["file"])
    elif file_path is not None:
        file_decls = [d for d in graph["declarations"] if d["file"] == file_path]
        if not file_decls and file_path not in graph["files"]:
            raise TheoryError("missing Lean file")
        direct_files.add(file_path)
        for item in file_decls:
            direct_seeds.add(item["name"])

    downstream = transitive_fn(graph, direct_seeds)
    affected_decls_set = direct_seeds | set(downstream.keys())
    affected_files_set = set(direct_files) | {
        by_name[name]["file"] for name in affected_decls_set if name in by_name
    }

    affected_declarations: list[dict[str, Any]] = []
    for name in sorted(direct_seeds):
        if name in by_name:
            node = by_name[name]
            affected_declarations.append(
                {
                    "name": name,
                    "file": node["file"],
                    "line": node["line"],
                    "kind": node["kind"],
                    "impact": "direct",
                    "via": [name],
                }
            )
    for name in sorted(downstream):
        node = by_name[name]
        affected_declarations.append(
            {
                "name": name,
                "file": node["file"],
                "line": node["line"],
                "kind": node["kind"],
                "impact": "transitive",
                "via": downstream[name],
            }
        )

    affected_receipts: list[dict[str, Any]] = []
    affected_receipt_ids: set[str] = set()
    checked_turning_stale = 0
    for rec in receipts:
        preview = rec["preview"]
        target = preview["target"]
        source_files = set(preview.get("source_digests", {}).keys())
        reason: str | None = None
        if block_id is not None and preview.get("block_id") == block_id:
            reason = "assumption_block_changed"
        elif target["name"] in affected_decls_set:
            reason = (
                "target_declaration_changed"
                if target["name"] in direct_seeds
                else "upstream_declaration_changed"
            )
        elif source_files & affected_files_set:
            reason = "dependency_file_changed"
        if reason is None:
            continue
        rid = rec["receipt_id"]
        affected_receipt_ids.add(rid)
        cur_status = str(rec.get("status") or "unknown")
        will_stale = cur_status == "checked"
        if will_stale:
            checked_turning_stale += 1
        affected_receipts.append(
            {
                "receipt_id": rid,
                "declaration": target["name"],
                "file": target["file"],
                "line": target["line"],
                "block_id": preview.get("block_id"),
                "current_status": cur_status,
                "projected_status": "stale",
                "will_turn_stale": will_stale,
                "reason": reason,
            }
        )
    affected_receipts.sort(key=lambda r: (r["file"], r["declaration"], r["receipt_id"]))

    manuscript_lines, tex_read = _scan_tex_impacts(
        project,
        walk_files=walk_files,
        safe_read_text=safe_read_text,
        affected_decls=affected_decls_set,
        affected_files=affected_files_set,
        affected_receipt_ids=affected_receipt_ids,
        block_id=block_id,
    )

    return {
        "mode": "preview_only",
        "target": {"block_id": block_id, "file": file_path, "declaration": decl_name},
        "affected_declarations": affected_declarations,
        "affected_receipts": affected_receipts,
        "affected_manuscript_lines": manuscript_lines,
        "unread_manuscripts": list(tex_read.unread),
        "summary": {
            "direct_declarations": len(direct_seeds),
            "transitive_declarations": len(downstream),
            "total_declarations": len(affected_declarations),
            "affected_receipts": len(affected_receipts),
            "checked_receipts_turning_stale": checked_turning_stale,
            "affected_manuscript_lines": len(manuscript_lines),
            "manuscripts_complete": tex_read.complete and not tex_read.unread,
            "has_impact": bool(affected_declarations or affected_receipts or manuscript_lines),
        },
    }
