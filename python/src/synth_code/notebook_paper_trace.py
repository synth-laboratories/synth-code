"""Reverse manuscript-to-evidence traceability from TeX line or SyncTeX location (§9.2)."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .notebook_evidence import EvidencePin, EvidenceStatus, EvidenceStore
from .notebook_limited import cut_text
from .notebook_paper import (
    PaperError,
    _candidates,
    _static_source,
    decode,
    main_files,
    owner_state,
    read_file,
    relative,
    scan,
)
from .notebook_paper_bib import project_bib
from .notebook_paper_refs import lean_references
from .notebook_project import NotebookProject, ProjectSnapshot, _open_root
from .notebook_theory import _project_receipts
from .notebook_theory_epistemic import epistemic_summary
from .notebook_theory_source import TheoryError, declarations

__all__ = ["trace_evidence"]

_DEFAULT_RADIUS = LIMITS.notebook_paper_trace_default_radius
_MAX_RADIUS = LIMITS.notebook_paper_trace_max_radius
_MAX_LEAN_FILES = LIMITS.notebook_paper_trace_max_lean_files
_MAX_WALK_ENTRIES = LIMITS.notebook_paper_trace_max_walk_entries
_MAX_LEAN_BYTES = LIMITS.notebook_paper_trace_max_lean_bytes

_ENV_NAMES = r"figure\*?|table\*?|equation\*?|align\*?|theorem|lemma|proposition|corollary"
_ENV_BEGIN = re.compile(rf"\\begin\{{({_ENV_NAMES})\}}")
_ENV_END = re.compile(rf"\\end\{{({_ENV_NAMES})\}}")
_SYNTH_EV = re.compile(
    r"%[ \t]*synth-evidence:[ \t]*([A-Za-z0-9_-]{1,128})(?:[ \t]+rev:([a-fA-F0-9]{6,64}))?"
)
_EV_REF = re.compile(r"(?<![A-Za-z0-9_.-])ev:([A-Za-z0-9_-]{1,128})")
_GRAPHICS = re.compile(r"\\includegraphics\*?\s*(?:\[[^\]\n]{0,512}\]\s*)?\{([^{}\n]{1,1024})\}")
_CITE = re.compile(
    r"\\(?:cite|citep|citet|citealt|citealp|citeauthor|citeyear|autocite|textcite|"
    r"parencite|footcite|nocite)\*?\s*(?:\[[^\]\n]{0,512}\]\s*){0,2}\{([^{}\n]{1,1024})\}"
)


def _block_index(snapshot: ProjectSnapshot) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for page in snapshot.pages:
        for blk in page.blocks:
            first = cut_text(blk.text.strip().splitlines()[0], LIMITS.notebook_title_chars) if blk.text.strip() else ""
            out[blk.id] = {
                "page_id": page.id,
                "page_title": page.title,
                "block_id": blk.id,
                "excerpt": first,
            }
    return out


def _bounded_window(lines: list[str], line: int, radius: int) -> tuple[int, int, str | None]:
    total, idx = len(lines), line - 1
    env_name: str | None = None
    env_start: int | None = None
    for up in range(idx, max(-1, idx - _MAX_RADIUS - 1), -1):
        m = _ENV_BEGIN.search(lines[up])
        if m:
            cand = m.group(1)
            if not any(f"\\end{{{cand}}}" in lines[k] for k in range(up, idx)):
                env_name, env_start = cand, up
                break
        if up < idx and _ENV_END.search(lines[up]):
            break
    if env_start is not None and env_name is not None:
        env_end = next(
            (d for d in range(idx, min(total, idx + _MAX_RADIUS + 1)) if f"\\end{{{env_name}}}" in lines[d]),
            min(total - 1, idx + radius),
        )
        while env_start > max(0, idx - _MAX_RADIUS) and lines[env_start - 1].lstrip().startswith("%"):
            env_start -= 1
        return max(1, env_start + 1), min(total, env_end + 1), env_name

    lo, hi = max(0, idx - radius), min(total - 1, idx + radius)
    start_idx = idx
    while start_idx > lo and lines[start_idx - 1].strip():
        start_idx -= 1
    while start_idx > lo and lines[start_idx - 1].lstrip().startswith("%"):
        start_idx -= 1
    end_idx = idx
    while end_idx < hi and lines[end_idx + 1].strip():
        end_idx += 1
    return start_idx + 1, end_idx + 1, None


def _resolve_pin(
    ref_id: str,
    by_id: dict[str, EvidencePin],
    by_rev: dict[str, EvidencePin],
    all_pins: list[EvidencePin],
) -> EvidencePin | None:
    if ref_id in by_id:
        return by_id[ref_id]
    if ref_id in by_rev:
        return by_rev[ref_id]
    matches = [p for p in all_pins if p.evidence_id.startswith(ref_id) or p.revision.startswith(ref_id)]
    if len({p.evidence_id for p in matches}) == 1 and matches:
        return matches[-1]
    return None


def _lean_declarations_map(project: NotebookProject) -> tuple[dict[str, dict[str, Any]], bool]:
    """The declarations, and whether every Lean file was read: a name absent from a full read is missing."""
    found: dict[str, dict[str, Any]] = {}
    complete = True
    scanned = 0
    visited = 0
    with _open_root(project.root) as root_fd:

        def visit(fd: int, prefix: str, depth: int) -> None:
            nonlocal complete, scanned, visited
            if depth > 16:
                complete = False
                return
            with os.scandir(fd) as entries:
                for entry in sorted(entries, key=lambda e: e.name):
                    visited += 1
                    if visited > _MAX_WALK_ENTRIES:
                        complete = False
                        return
                    if entry.name.startswith(".") or entry.is_symlink():
                        continue
                    rel = prefix + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name in {"build", "node_modules", "__pycache__"}:
                            continue
                        child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
                        try:
                            visit(child, rel + "/", depth + 1)
                        finally:
                            os.close(child)
                    elif entry.name.endswith(".lean") and entry.name != "lakefile.lean":
                        if scanned >= _MAX_LEAN_FILES:
                            complete = False
                            return
                        scanned += 1
                        try:
                            ffd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                        except OSError:
                            complete = False
                            continue
                        try:
                            info = os.fstat(ffd)
                            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_LEAN_BYTES:
                                complete = False
                                continue
                            with os.fdopen(ffd, "rb") as stream:
                                raw = stream.read(_MAX_LEAN_BYTES + 1)
                            ffd = -1
                        finally:
                            if ffd >= 0:
                                os.close(ffd)
                        if len(raw) > _MAX_LEAN_BYTES:
                            complete = False
                            continue
                        try:
                            for decl in declarations(rel, raw):
                                found[decl.name] = {
                                    "name": decl.name,
                                    "file": decl.file,
                                    "line": decl.line,
                                    "kind": decl.kind,
                                    "statement": decl.statement,
                                    "source_digest": decl.source_digest,
                                }
                        except TheoryError:
                            complete = False
                            continue

        visit(root_fd, "", 0)
    return found, complete


def _pin_status(store: EvidenceStore, pin: EvidencePin) -> str:
    match store.status(pin):
        case EvidenceStatus.CURRENT:
            return "current"
        case EvidenceStatus.UNPINNED:
            return "unpinned"
        case EvidenceStatus.MISSING:
            return "missing"
        case EvidenceStatus.WITHDRAWN:
            return "withdrawn"
        case EvidenceStatus.STALE | EvidenceStatus.SUPERSEDED:
            return "stale"


def _latest_receipt(records: list[dict[str, Any]], decl_name: str) -> dict[str, Any] | None:
    matched = [r for r in records if r["preview"]["target"]["name"] == decl_name]
    return max(matched, key=lambda r: str(r.get("created_at") or "")) if matched else None


_UNRESOLVED_STATUSES = frozenset({
    "missing",
    "not_checked",
    "stale",
    "withdrawn",
    "sorry",
    "unapproved_axioms",
    "unverified_axioms",
    "correspondence_disagrees",
    "unchecked",
    "failed",
    "refused",
    "limited",
    "cancelled",
    "in_doubt",
    "unconfirmed",
    "unavailable",
})


def _lean_trace_status(cs: str, ax: str, cr: str) -> str:
    if cs != "compiled":
        return cs
    if ax == "sorry":
        return "sorry"
    if ax == "unapproved":
        return "unapproved_axioms"
    if ax != "clean":
        return "unverified_axioms"
    if cr == "agrees":
        return "verified"
    if cr == "disagrees":
        return "correspondence_disagrees"
    return "checked_unreviewed"


def _trace_item(
    kind: str, line: int, match: str, status: str, label: str, detail: dict[str, Any], jump: dict[str, Any]
) -> dict[str, Any]:
    return {
        "kind": kind,
        "line": line,
        "match": match,
        "status": status,
        "label": label,
        "detail": detail,
        "jump_target": jump,
    }


def trace_evidence(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Resolve provenance links around a TeX file:line back to evidence, figures, .bib, and Lean."""
    raw_path = params.get("tex_path") if "tex_path" in params else params.get("path")
    if not isinstance(raw_path, str):
        raise PaperError("missing tex_path")
    tex_path = relative(raw_path)
    if not tex_path.lower().endswith(".tex"):
        raise PaperError("trace_evidence requires a .tex file")

    raw_line = params.get("line")
    if type(raw_line) is not int or raw_line < 1:
        raise PaperError("invalid trace line")
    raw_radius = params.get("radius", _DEFAULT_RADIUS)
    if type(raw_radius) is not int or not 0 <= raw_radius <= _MAX_RADIUS:
        raise PaperError("invalid trace radius")

    lines = decode(read_file(project, tex_path)).splitlines()
    if not lines or raw_line > len(lines):
        raise PaperError("trace line out of range")

    win_start, win_end, env_name = _bounded_window(lines, raw_line, raw_radius)
    snapshot = project.read()
    blocks = _block_index(snapshot)
    store = EvidenceStore(project)
    all_pins = store.pins()
    by_id = {p.evidence_id: p for p in all_pins}
    by_rev = {p.revision: p for p in all_pins}
    by_source: dict[str, list[EvidencePin]] = {}
    for pin in all_pins:
        if not pin.withdrawn and pin.source_path:
            by_source.setdefault(pin.source_path, []).append(pin)

    paper_files = scan(project)
    mains = main_files(paper_files)
    bib_entries, _, _ = project_bib(paper_files)
    bib_by_key = {entry["key"]: entry for entry in bib_entries}
    lean_map, lean_complete = _lean_declarations_map(project)
    _ = owner_state(project, owner, create=False)
    receipts = _project_receipts(owner, snapshot.project_id)
    source_cache: dict[str, str | None] = {}

    traces: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()

    def add(item: dict[str, Any]) -> None:
        key = (item["kind"], item["match"], item["line"])
        if key not in seen:
            seen.add(key)
            traces.append(item)

    for lineno in range(win_start, win_end + 1):
        raw_text = lines[lineno - 1]
        active_text = _static_source(raw_text)

        # 1. % synth-evidence: <id> [rev:<hex>] and ev:<id> anchors
        ev_refs: list[tuple[str, str | None]] = [(m.group(1), m.group(2)) for m in _SYNTH_EV.finditer(raw_text)]
        seen_ev = {eid for eid, _ in ev_refs}
        ev_refs.extend((m.group(1), None) for m in _EV_REF.finditer(raw_text) if m.group(1) not in seen_ev)
        for ref_id, expected_rev in ev_refs:
            pin = _resolve_pin(ref_id, by_id, by_rev, all_pins)
            if pin is None:
                add(_trace_item("evidence", lineno, ref_id, "missing", f"ev:{ref_id}", {},
                                {"kind": "evidence", "evidence_id": ref_id, "missing": True}))
                continue
            pin_st = _pin_status(store, pin)
            rev_mismatch = bool(expected_rev and not pin.revision.startswith(expected_rev.lower()))
            if rev_mismatch and pin_st == "current":
                pin_st = "stale"
            blk = blocks.get(pin.block_id)
            add(_trace_item(
                "evidence", lineno, ref_id, pin_st, pin.locator or pin.source_path or pin.evidence_id,
                {"evidence_id": pin.evidence_id, "revision": pin.revision, "evidence_kind": pin.kind,
                 "source_path": pin.source_path, "locator": pin.locator, "run_id": pin.run_id,
                 "method": pin.method, "rev_mismatch": rev_mismatch,
                 "block_excerpt": blk["excerpt"] if blk else ""},
                {"kind": "evidence", "evidence_id": pin.evidence_id, "revision": pin.revision,
                 "block_id": pin.block_id, "page_id": blk["page_id"] if blk else None,
                 "run_id": pin.run_id, "source_path": pin.source_path},
            ))

        # 2. \includegraphics{...} -> resolved figure & pinned experiment/comparison
        for m in _GRAPHICS.finditer(active_text):
            target = m.group(1).strip()
            matched_path = next((c for c in _candidates("includegraphics", target, tex_path, mains) if c in paper_files), None)
            fig_pins = (by_source.get(matched_path, []) if matched_path else []) or by_source.get(target, [])
            pin = fig_pins[-1] if fig_pins else None
            blk = blocks.get(pin.block_id) if pin else None
            if pin is not None:
                st = _pin_status(store, pin)
                jump: dict[str, Any] = {
                    "kind": "figure", "path": matched_path or target, "evidence_id": pin.evidence_id,
                    "revision": pin.revision, "block_id": pin.block_id,
                    "page_id": blk["page_id"] if blk else None, "run_id": pin.run_id,
                }
            elif matched_path is not None:
                st, jump = "unpinned", {"kind": "figure", "path": matched_path, "exists": True}
            else:
                st, jump = "missing", {"kind": "figure", "path": target, "exists": False}
            add(_trace_item(
                "figure", lineno, target, st, matched_path or target,
                {"path": matched_path or target, "exists": matched_path is not None,
                 "evidence_id": pin.evidence_id if pin else None, "revision": pin.revision if pin else None,
                 "run_id": pin.run_id if pin else None, "method": pin.method if pin else None,
                 "block_excerpt": blk["excerpt"] if blk else ""},
                jump,
            ))

        # 3. \cite{...} -> resolved .bib entry
        for m in _CITE.finditer(active_text):
            for key in (part.strip() for part in m.group(1).split(",") if part.strip()):
                if key.startswith("ev:"):
                    continue  # Section 1 traces it to the pin, which is where our own drafts cite.
                entry = bib_by_key.get(key)
                if entry is None:
                    add(_trace_item("citation", lineno, key, "missing", key, {"key": key},
                                    {"kind": "citation", "bib_key": key, "missing": True}))
                else:
                    summary = cut_text(" · ".join(
                        p for p in (entry.get("author"), entry.get("year"), entry.get("title")) if p
                    ), LIMITS.notebook_row_chars)
                    add(_trace_item(
                        "citation", lineno, key, "current", summary or key,
                        {"key": key, "title": entry.get("title", ""), "author": entry.get("author", ""),
                         "year": entry.get("year", ""), "venue": entry.get("venue", ""),
                         "source": entry.get("source", ""), "line": entry.get("line", 1)},
                        {"kind": "citation", "bib_key": key, "path": entry.get("source", ""),
                         "line": entry.get("line", 1)},
                    ))

        # 4. lean:<decl> / FE\d+.<decl> / qualified Lean declarations
        for decl_name in lean_references(raw_text, prose=active_text, known=lean_map):
            decl = lean_map.get(decl_name)
            receipt = _latest_receipt(receipts, decl_name)
            if decl is None:
                add(_trace_item("lean", lineno, decl_name, "missing" if lean_complete else "not_checked", decl_name,
                                {"declaration": decl_name},
                                {"kind": "lean", "declaration": decl_name, "missing": True}))
                continue
            bid = receipt["preview"]["block_id"] if receipt else None
            ep, _, _ = epistemic_summary(
                project, snapshot, receipt, block_id=bid, file=decl["file"], name=decl["name"],
                source_cache=source_cache,
            )
            cs, ax, cr = ep["compiles"]["state"], ep["axioms"]["state"], ep["correspondence"]["state"]
            st_val = _lean_trace_status(cs, ax, cr)
            blk = blocks.get(bid) if bid else None
            add(_trace_item(
                "lean", lineno, decl_name, st_val, f"{decl['name']} · {decl['file']}:L{decl['line']}",
                {"declaration": decl["name"], "file": decl["file"], "line": decl["line"],
                 "decl_kind": decl["kind"], "receipt_id": receipt["receipt_id"] if receipt else None,
                 "compile_state": cs, "axiom_state": ax, "correspondence_state": cr,
                 "question_scope_state": ep["question_scope"]["state"]},
                {"kind": "lean", "declaration": decl["name"], "path": decl["file"], "line": decl["line"],
                 "receipt_id": receipt["receipt_id"] if receipt else None,
                 "block_id": bid, "page_id": blk["page_id"] if blk else None},
            ))

    traces.sort(key=lambda t: (abs(t["line"] - raw_line), t["line"], t["kind"], t["match"]))
    return {
        "tex_path": tex_path,
        "line": raw_line,
        "window": {"start_line": win_start, "end_line": win_end, "environment": env_name},
        "traces": traces,
        "counts": {
            "total": len(traces),
            "evidence": sum(1 for t in traces if t["kind"] == "evidence"),
            "figure": sum(1 for t in traces if t["kind"] == "figure"),
            "citation": sum(1 for t in traces if t["kind"] == "citation"),
            "lean": sum(1 for t in traces if t["kind"] == "lean"),
            "unresolved": sum(1 for t in traces if t["status"] in _UNRESOLVED_STATUSES),
        },
    }
