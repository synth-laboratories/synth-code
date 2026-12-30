"""Manuscript-vs-evidence, experiment, Lean, BibTeX, and asset consistency audit (§9.2)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import asdict
from enum import StrEnum
from pathlib import Path
from typing import Any

from .notebook_conjecture import DeclarationRole, witnessed_by
from .notebook_evidence import EvidencePin, EvidenceRelation, EvidenceStatus, EvidenceStore
from .notebook_evidence_source import EvidenceError, SourceMissing
from .notebook_lean_assumptions import AssumptionState, WitnessTarget, stored_assumptions
from .notebook_outline import block_metadata
from .notebook_paper import (
    _EXTENSIONS,
    _MAX_FILES,
    _MAX_TOTAL,
    PaperError,
    _candidates,
    _static_source,
    decode,
    main_files,
    owner_state,
    read_file,
    relative,
)
from .notebook_paper_audit_inputs import Unchecked, UncheckedCode, experiment_run_inputs, lean_catalog
from .notebook_paper_authors import author_notices
from .notebook_paper_bib import ENTRIES_LEFT, NOT_TEXT, bib_cite, bib_search, parse_bib, project_bib
from .notebook_paper_blocks import SAFE_GRAPHIC_PATH
from .notebook_paper_evidence import _EV_REF, _pin_status_map
from .notebook_paper_insert import insert_apply, insert_preview
from .notebook_paper_refs import lean_references
from .notebook_paper_scope import QuestionState, question_source, question_state
from .notebook_project import NotebookProject, ProjectSnapshot, _open_root
from .notebook_theory import _project_receipts
from .notebook_theory_epistemic import (
    AxiomState,
    CompileState,
    claim_block,
    current_judgment,
    epistemic_summary,
    latest_receipt,
)

__all__ = [
    "AuditKind",
    "AuditStatus",
    "audit_manuscript",
    "bib_cite",
    "bib_search",
    "insert_apply",
    "insert_preview",
    "parse_bib",
]

_CITE_SCAN = re.compile(
    r"\\(?:cite|citep|citet|citealt|citealp|citeauthor|citeyear|autocite|textcite|"
    r"parencite|footcite|nocite)\*?\s*(?:\[[^\]\n]{0,512}\]\s*){0,2}\{([^{}\n]{1,1024})\}"
)
_BIBITEM_SCAN = re.compile(r"\\bibitem\s*(?:\[[^\]\n]{0,512}\]\s*)?\{([^{}\n]{1,512})\}")
_GRAPHICS_SCAN = re.compile(
    r"\\includegraphics\*?\s*(?:\[[^\]\n]{0,512}\]\s*)?\{([^{}\n]{1,1024})\}"
)
_SYNTH_EVIDENCE_RE = re.compile(
    r"^[ \t]*%[ \t]*synth-evidence:[ \t]*([a-zA-Z0-9_-]{1,128})"
    r"(?:[ \t]+rev:([a-fA-F0-9]{6,64}))?(?:[ \t]|$)"
)
_DANGEROUS_TEX_RE = re.compile(
    r"\\(?:immediate\s*\\(?:write|openout|openin)\b|write\s*18\b|openin\b|openout\b)"
)
_INPUT_BRACED_SCAN = re.compile(r"\\(?:input|include)\s*\{([^{}\n]{1,1024})\}")
_INPUT_BARE_SCAN = re.compile(r"\\input[ \t]+([^\s%{}\n]{1,1024})")
_BIB_UNCHECKED = {NOT_TEXT: UncheckedCode.BIB_NOT_TEXT, ENTRIES_LEFT: UncheckedCode.BIB_ENTRIES_LEFT}


_QUESTION_LABELS = {
    QuestionState.CHANGED: "Assumptions changed",
    QuestionState.MISSING: "Question missing",
}


class AuditStatus(StrEnum):
    CONSISTENT = "consistent"
    ISSUES = "issues"
    INCOMPLETE = "incomplete"


class AuditKind(StrEnum):
    STALE_EVIDENCE_REF = "stale_evidence_ref"
    UNVERIFIED_FORMAL_CLAIM = "unverified_formal_claim"
    MISSING_CITATION_KEY = "missing_citation_key"
    MISSING_FIGURE_ASSET = "missing_figure_asset"
    UNSAFE_TEX_DIRECTIVE = "unsafe_tex_directive"


def _check_pin_experiment_drift(
    project: NotebookProject,
    pin: EvidencePin,
    runs: dict[str, dict[str, Any]],
    source_hashes: dict[str, str | None],
    unchecked: Unchecked,
) -> tuple[str, list[str]] | None:
    store = EvidenceStore(project)
    candidates: list[tuple[str, str, bool]] = []
    if pin.run_id and pin.run_id in runs:
        run_meta = runs[pin.run_id]
        p_path = run_meta.get("parameters_path")
        for item in run_meta.get("inputs", []):
            if (
                isinstance(item, dict)
                and isinstance(item.get("relative_path"), str)
                and isinstance(item.get("sha256"), str)
            ):
                candidates.append(
                    (item["relative_path"], item["sha256"], item["relative_path"] == p_path)
                )
    if pin.kind == "experiment":
        try:
            parsed = json.loads(pin.outcome)
            if isinstance(parsed, dict) and isinstance(parsed.get("run"), dict):
                run_obj = parsed["run"]
                p_path = run_obj.get("parameters_path")
                for item in run_obj.get("inputs", []):
                    if (
                        isinstance(item, dict)
                        and isinstance(item.get("relative_path"), str)
                        and isinstance(item.get("sha256"), str)
                    ):
                        is_param = item["relative_path"] == p_path or item[
                            "relative_path"
                        ].endswith(".json")
                        candidates.append((item["relative_path"], item["sha256"], is_param))
        except (ValueError, TypeError):
            pass
    changed_params: list[str] = []
    changed_other: list[str] = []
    for rel_path, expected_sha, is_param in candidates:
        if rel_path not in source_hashes:
            try:
                source_hashes[rel_path] = hashlib.sha256(store._source(rel_path)).hexdigest()
            except SourceMissing:
                source_hashes[rel_path] = None
            except EvidenceError:
                unchecked.add(UncheckedCode.INPUT_UNREADABLE, rel_path)
                continue
        if source_hashes[rel_path] != expected_sha:
            (changed_params if is_param else changed_other).append(rel_path)
    if changed_params:
        return "parameters_changed", sorted(set(changed_params))
    if changed_other:
        return "experiment_input_changed", sorted(set(changed_other))
    return None


def _issue(
    kind: AuditKind,
    file: str,
    line: int,
    target: str,
    code: str,
    label: str,
    *,
    severity: str = "warn",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind.value,
        "severity": severity,
        "file": file,
        "line": line,
        "location": f"{file}:{line}",
        "target": target,
        "code": code,
        "label": label,
        "detail": detail or {},
    }


def _check_pinned_review(
    snapshot: ProjectSnapshot, receipts: dict[str, dict[str, Any]], pin: EvidencePin, file: str, line: int, target: str
) -> dict[str, Any] | None:
    """A review recorded after its check was pinned: the pin, and so the paper, still says the earlier one."""
    if pin.kind != "formal" or pin.run_id not in receipts:
        return None
    if current_judgment(snapshot, receipts[pin.run_id]) in (None, pin.review):
        return None
    label = "Correspondence review changed"
    return _issue(AuditKind.STALE_EVIDENCE_REF, file, line, target, "review_changed", label)


def _check_question(
    snapshot: ProjectSnapshot, raw_line: str, file: str, line: int, unchecked: Unchecked
) -> dict[str, Any] | None:
    """Assumptions that the paper took from a question which now states others, or is gone."""
    source = question_source(raw_line)
    if source is None:
        return None
    state = question_state(snapshot, source)
    if state is QuestionState.NOT_RECORDED:
        unchecked.add(UncheckedCode.ASSUMPTIONS_NOT_RECORDED, f"{file}:{line}")
    if state not in _QUESTION_LABELS:
        return None
    label = _QUESTION_LABELS[state]
    return _issue(AuditKind.STALE_EVIDENCE_REF, file, line, source.block_id, state.value, label)


def _check_pin_relation(
    pin: EvidencePin, file: str, line: int, target: str
) -> dict[str, Any] | None:
    if pin.relation == EvidenceRelation.SUPPORTING:
        return None
    if pin.relation == EvidenceRelation.CONTRARY:
        return _issue(
            AuditKind.STALE_EVIDENCE_REF, file, line, target, "evidence_contrary",
            "Contrary evidence", severity="error", detail={"relation": pin.relation},
        )
    if pin.relation == EvidenceRelation.FAILED:
        return _issue(
            AuditKind.STALE_EVIDENCE_REF, file, line, target, "evidence_failed",
            "Failed evidence", severity="error", detail={"relation": pin.relation},
        )
    if pin.relation == EvidenceRelation.INCONCLUSIVE:
        return _issue(
            AuditKind.STALE_EVIDENCE_REF, file, line, target, "evidence_inconclusive",
            "Inconclusive evidence", severity="warn", detail={"relation": pin.relation},
        )
    return _issue(
        AuditKind.STALE_EVIDENCE_REF, file, line, target, f"evidence_{pin.relation}",
        f"Evidence {pin.relation}", severity="warn", detail={"relation": pin.relation},
    )


def _is_counterexample_decl(
    snapshot: ProjectSnapshot, block_id: str | None, target_file: str, decl_name: str
) -> bool:
    block = claim_block(snapshot, block_id)
    if block is None:
        return False
    links = block_metadata(block).get("declaration_links", ())
    return any(
        isinstance(entry, dict)
        and entry.get("file") == target_file
        and entry.get("name") == decl_name
        and entry.get("role") == DeclarationRole.COUNTEREXAMPLE.value
        for entry in links
    )


def _assumptions_witnessed(
    project: NotebookProject,
    snapshot: ProjectSnapshot,
    receipts: list[dict[str, Any]],
    latest: dict[str, Any],
    source_cache: dict[str, str | None],
) -> bool:
    plan = latest["preview"]
    target = plan["target"]
    block_id = plan.get("block_id")
    block = claim_block(snapshot, block_id)
    if block is None:
        return False
    links = block_metadata(block).get("declaration_links", ())
    theorem = WitnessTarget(target["file"], target["name"])
    ours_libs = (plan.get("tool_digest"), (plan.get("lean_project") or {}).get("compiled_stat_sha256"))
    for w_file, w_name in {(entry.get("file"), entry.get("name")) for entry in links if isinstance(entry, dict)}:
        if theorem not in witnessed_by(links, w_file, w_name):
            continue
        found = latest_receipt(receipts, file=w_file, name=w_name, block_id=block_id)
        if found is None or asdict(theorem) not in found["preview"].get("witness_of", ()):
            continue
        theirs = found["preview"]
        theirs_libs = (theirs.get("tool_digest"), (theirs.get("lean_project") or {}).get("compiled_stat_sha256"))
        summary, _, _ = epistemic_summary(project, snapshot, found, source_cache=source_cache)
        if (
            summary["compiles"]["check_status"] == "checked"
            and summary["compiles"]["state"] == CompileState.COMPILED
            and summary["axioms"]["state"] == AxiomState.CLEAN
            and plan["source_digests"].items() <= theirs["source_digests"].items()
            and ours_libs == theirs_libs
        ):
            return True
    return False


def _check_lean_declaration(
    project: NotebookProject,
    snapshot,
    receipts: list[dict[str, Any]],
    decl_name: str,
    file: str,
    line: int,
    source_cache: dict[str, str | None],
    *,
    decl_file: str | None = None,
    block_id: str | None = None,
) -> dict[str, Any] | None:
    matching = [
        r for r in receipts
        if r["preview"]["target"]["name"] == decl_name
        and (decl_file is None or r["preview"]["target"]["file"] == decl_file)
    ]
    if not matching:
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "check_missing",
            "Lean check missing",
            severity="error",
        )
    latest = max(matching, key=lambda item: str(item.get("created_at") or ""))
    epistemic, _, _ = epistemic_summary(project, snapshot, latest, source_cache=source_cache)
    compiles = epistemic["compiles"]
    axioms = epistemic["axioms"]
    corr = epistemic["correspondence"]
    meta = {"receipt_id": latest["receipt_id"], "epistemic_summary": epistemic}
    target_file = latest["preview"]["target"]["file"]
    resolved_block = block_id or latest["preview"].get("block_id")
    if (
        epistemic["question_scope"].get("link_role") == DeclarationRole.COUNTEREXAMPLE.value
        or _is_counterexample_decl(snapshot, resolved_block, target_file, decl_name)
    ):
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "counterexample_declaration",
            "Declaration is a counterexample",
            severity="error",
            detail=meta,
        )
    if compiles["state"] in {"stale", "unavailable"}:
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "check_stale",
            "Lean check stale",
            severity="error",
            detail=meta,
        )
    if compiles["state"] != "compiled":
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "check_failed",
            f"Lean check {compiles['state']}",
            severity="error",
            detail=meta,
        )
    if axioms["state"] == "sorry":
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "sorry_axiom",
            "Axioms: sorryAx",
            severity="error",
            detail=meta,
        )
    if axioms["state"] != "clean":
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "unapproved_axioms",
            f"Axioms: {axioms['state']}",
            severity="error",
            detail=meta,
        )
    try:
        assumed = stored_assumptions(latest)
    except ValueError:
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "assumptions_unread",
            "Assumptions unreadable",
            severity="error",
            detail=meta,
        )
    if assumed is not None and assumed.state not in {AssumptionState.NONE, AssumptionState.INHABITED}:
        if assumed.state is AssumptionState.CONTRADICTION:
            return _issue(
                AuditKind.UNVERIFIED_FORMAL_CLAIM,
                file,
                line,
                decl_name,
                "assumptions_contradict",
                "Assumptions contradict",
                severity="error",
                detail=meta,
            )
        if assumed.state is AssumptionState.UNREAD:
            return _issue(
                AuditKind.UNVERIFIED_FORMAL_CLAIM,
                file,
                line,
                decl_name,
                "assumptions_unread",
                "Assumptions not read",
                severity="error",
                detail=meta,
            )
        if not _assumptions_witnessed(project, snapshot, receipts, latest, source_cache):
            return _issue(
                AuditKind.UNVERIFIED_FORMAL_CLAIM,
                file,
                line,
                decl_name,
                "unwitnessed_assumptions",
                f"Assumptions not witnessed ({assumed.state.value})",
                severity="error",
                detail=meta,
            )
    if corr["state"] == "unreviewed":
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            "correspondence_pending",
            "Correspondence pending",
            severity="warn",
            detail=meta,
        )
    if corr["state"] != "agrees":
        return _issue(
            AuditKind.UNVERIFIED_FORMAL_CLAIM,
            file,
            line,
            decl_name,
            f"correspondence_{corr['state']}",
            f"Correspondence {corr['state']}",
            severity="error",
            detail=meta,
        )
    return None


def _audit_scan(project: NotebookProject) -> tuple[dict[str, bytes], set[str]]:
    """Scan regular project files for auditing while recording symlinks separately."""
    files: dict[str, bytes] = {}
    symlinks: set[str] = set()
    count = 0
    total = 0
    with _open_root(project.root) as root:

        def visit(fd: int, prefix: str, depth: int) -> None:
            nonlocal count, total
            if depth > 32:
                raise PaperError("paper tree too deep")
            with os.scandir(fd) as entries:
                for entry in entries:
                    count += 1
                    if count > 8192:
                        raise PaperError("paper inventory limit")
                    if entry.name.startswith("."):
                        continue
                    path = prefix + entry.name
                    if entry.is_symlink():
                        symlinks.add(unicodedata.normalize("NFC", path))
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        child = os.open(
                            entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd
                        )
                        try:
                            visit(child, path + "/", depth + 1)
                        finally:
                            os.close(child)
                    elif Path(path).suffix.lower() in _EXTENSIONS:
                        if len(files) >= _MAX_FILES:
                            raise PaperError("paper file count limit")
                        raw = read_file(project, path)
                        total += len(raw)
                        if total > _MAX_TOTAL:
                            raise PaperError("paper bytes limit")
                        files[path] = raw

        visit(root, "", 0)
    return files, symlinks


def _input_escape_error(
    project: NotebookProject,
    target: str,
    tex_path: str,
    mains: list[str],
    symlinks: set[str],
) -> str | None:
    clean = target.strip()
    if (
        not clean
        or clean.startswith(("/", "~"))
        or ".." in clean.split("/")
        or "\\" in clean
        or ":" in clean
        or "\0" in clean
    ):
        return "outside_project_root"
    for cand in _candidates("input", clean, tex_path, mains):
        norm = unicodedata.normalize("NFC", cand)
        if norm in symlinks or (project.root / cand).is_symlink():
            return "outside_project_root"
    return None


def _figure_exists_or_escape(
    project: NotebookProject,
    target: str,
    tex_path: str,
    mains: list[str],
    indexed_files: dict[str, str],
    symlinks: set[str],
) -> str | None:
    clean = target.strip()
    if (
        not clean
        or clean.startswith(("/", "~"))
        or ".." in clean.split("/")
        or "\\" in clean
        or ":" in clean
        or "\0" in clean
        or not SAFE_GRAPHIC_PATH.fullmatch(clean)
    ):
        return "outside_project_root"
    for cand in _candidates("includegraphics", clean, tex_path, mains):
        norm = unicodedata.normalize("NFC", cand)
        if norm in indexed_files:
            return None
        if norm in symlinks or (project.root / cand).is_symlink():
            return "outside_project_root"
    return "missing_asset"


def audit_manuscript(
    project: NotebookProject, owner: Path, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Audit .tex files against live Evidence, Experiment, Lean Theory, .bib, and assets."""
    params = params or {}
    owner_state(project, owner, create=False)
    only_path = params.get("path")
    if only_path is not None:
        only_path = relative(only_path)
        if not only_path.lower().endswith(".tex"):
            raise PaperError("audit target must be a .tex file")
    snapshot = project.read()
    files, symlinks = _audit_scan(project)
    mains = main_files(files)
    indexed = {unicodedata.normalize("NFC", p): p for p in files}
    bib_entries, _, bib_warnings = project_bib(files)
    bib_keys = {entry["key"] for entry in bib_entries}
    unchecked = Unchecked()
    for warning in bib_warnings:
        if code := _BIB_UNCHECKED.get(warning["detail"]):
            unchecked.add(code, warning["path"])
    bib_partly_read = unchecked.has(*_BIB_UNCHECKED.values())

    tex_sources: dict[str, str] = {}
    bibitem_keys: set[str] = set()
    for path in sorted(files):
        if not path.lower().endswith(".tex"):
            continue
        try:
            raw_text = decode(files[path])
        except PaperError:
            unchecked.add(UncheckedCode.TEX_NOT_TEXT, path)
            continue
        tex_sources[path] = raw_text
        for match in _BIBITEM_SCAN.finditer(_static_source(raw_text)):
            bibitem_keys.add(match.group(1).strip())

    pins, statuses = _pin_status_map(project)
    by_rev = {pin.revision: pin for pin in pins}
    by_eid: dict[str, list[EvidencePin]] = {}
    for pin in pins:
        by_eid.setdefault(pin.evidence_id, []).append(pin)
    runs = experiment_run_inputs(owner, snapshot.project_id, unchecked)
    source_hashes: dict[str, str | None] = {}
    lean_receipts = _project_receipts(owner, snapshot.project_id) if owner.is_dir() else []
    lean_by_id = {receipt["receipt_id"]: receipt for receipt in lean_receipts}
    lean_names = lean_catalog(project, unchecked) | {r["preview"]["target"]["name"] for r in lean_receipts}
    qualified_lean = {name for name in lean_names if "." in name}
    lean_cache: dict[str, str | None] = {}

    target_paths = [only_path] if only_path is not None else sorted(tex_sources)
    if only_path is not None and only_path not in tex_sources:
        raise PaperError("audit target unavailable")

    issues: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, str, str, str]] = set()

    def add(item: dict[str, Any]) -> None:
        sig = (item["file"], item["line"], item["kind"], item["target"], item["code"])
        if sig not in seen_keys:
            seen_keys.add(sig)
            issues.append(item)

    for path in target_paths:
        raw_text = tex_sources[path]
        static_text = _static_source(raw_text)
        anchor_revs_seen: set[tuple[str, str]] = set()
        for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
            question_issue = _check_question(snapshot, raw_line, path, line_no, unchecked)
            if question_issue is not None:
                add(question_issue)
            anchor = _SYNTH_EVIDENCE_RE.match(raw_line)
            if anchor:
                ev_id, rev_prefix = anchor.group(1), anchor.group(2)
                chain = by_eid.get(ev_id)
                if not chain and ev_id in by_rev:
                    chain = by_eid[by_rev[ev_id].evidence_id]
                if not chain:
                    add(
                        _issue(
                            AuditKind.STALE_EVIDENCE_REF,
                            path,
                            line_no,
                            ev_id,
                            "evidence_missing",
                            "Evidence missing",
                            severity="error",
                        )
                    )
                else:
                    head = chain[-1]
                    if not rev_prefix or head.revision.startswith(rev_prefix.lower()):
                        anchor_revs_seen.add((head.evidence_id, head.revision))
                    if head.withdrawn:
                        add(
                            _issue(
                                AuditKind.STALE_EVIDENCE_REF,
                                path,
                                line_no,
                                ev_id,
                                "evidence_withdrawn",
                                "Evidence withdrawn",
                                severity="error",
                            )
                        )
                    elif rev_prefix and not head.revision.startswith(rev_prefix.lower()):
                        add(
                            _issue(
                                AuditKind.STALE_EVIDENCE_REF,
                                path,
                                line_no,
                                ev_id,
                                "revision_changed",
                                "Evidence revision changed",
                                severity="warn",
                                detail={
                                    "recorded_rev": rev_prefix,
                                    "current_rev": head.revision[:12],
                                },
                            )
                        )
                    else:
                        if rel_issue := _check_pin_relation(head, path, line_no, ev_id):
                            add(rel_issue)
                        drift = _check_pin_experiment_drift(project, head, runs, source_hashes, unchecked)
                        if drift is not None:
                            code, changed = drift
                            add(
                                _issue(
                                    AuditKind.STALE_EVIDENCE_REF,
                                    path,
                                    line_no,
                                    ev_id,
                                    code,
                                    (
                                        "Experiment parameters changed"
                                        if code == "parameters_changed"
                                        else "Experiment inputs changed"
                                    ),
                                    severity="warn",
                                    detail={"changed_inputs": changed, "run_id": head.run_id},
                                )
                            )
                        else:
                            cur = statuses[head.revision]
                            if cur == EvidenceStatus.STALE.value:
                                param_hit = any(
                                    p.endswith(".json") or "param" in p.casefold()
                                    for p, _ in head.inputs
                                )
                                add(
                                    _issue(
                                        AuditKind.STALE_EVIDENCE_REF,
                                        path,
                                        line_no,
                                        ev_id,
                                        "parameters_changed"
                                        if param_hit
                                        else "source_or_input_changed",
                                        "Experiment parameters changed"
                                        if param_hit
                                        else "Evidence stale",
                                        severity="warn",
                                    )
                                )
                            elif cur == EvidenceStatus.MISSING.value:
                                add(
                                    _issue(
                                        AuditKind.STALE_EVIDENCE_REF,
                                        path,
                                        line_no,
                                        ev_id,
                                        "evidence_source_missing",
                                        "Evidence source missing",
                                        severity="error",
                                    )
                                )
                        if head.kind == "formal":
                            rec = lean_by_id.get(head.run_id)
                            decl = rec["preview"]["target"]["name"] if rec else head.locator
                            decl_file = rec["preview"]["target"]["file"] if rec else head.source_path
                            formal_issue = _check_lean_declaration(
                                project, snapshot, lean_receipts, decl, path, line_no, lean_cache,
                                decl_file=decl_file, block_id=head.block_id,
                            )
                            if formal_issue is not None:
                                add(formal_issue)
                            review_issue = _check_pinned_review(snapshot, lean_by_id, head, path, line_no, ev_id)
                            if review_issue is not None:
                                add(review_issue)

            for ev_match in _EV_REF.finditer(raw_line):
                ref_id = ev_match.group(1)
                pin = by_rev.get(ref_id)
                if pin is None and len(ref_id) >= 8:
                    matches = [p for p in pins if p.revision.startswith(ref_id)]
                    pin = matches[0] if len(matches) == 1 else None
                if pin is None:
                    add(
                        _issue(
                            AuditKind.STALE_EVIDENCE_REF,
                            path,
                            line_no,
                            f"ev:{ref_id}",
                            "evidence_missing",
                            "Evidence missing",
                            severity="error",
                        )
                    )
                elif (pin.evidence_id, pin.revision) not in anchor_revs_seen:
                    ev_target = f"ev:{pin.revision[:12]}"
                    drift = _check_pin_experiment_drift(project, pin, runs, source_hashes, unchecked)
                    cur = statuses[pin.revision]
                    if drift is not None:
                        code, changed = drift
                        add(
                            _issue(
                                AuditKind.STALE_EVIDENCE_REF,
                                path,
                                line_no,
                                ev_target,
                                code,
                                (
                                    "Experiment parameters changed"
                                    if code == "parameters_changed"
                                    else "Experiment inputs changed"
                                ),
                                severity="warn",
                                detail={"changed_inputs": changed},
                            )
                        )
                    elif cur not in {EvidenceStatus.CURRENT.value, EvidenceStatus.UNPINNED.value}:
                        add(
                            _issue(
                                AuditKind.STALE_EVIDENCE_REF,
                                path,
                                line_no,
                                ev_target,
                                "revision_changed"
                                if cur == EvidenceStatus.SUPERSEDED.value
                                else f"evidence_{cur}",
                                f"Evidence {cur}",
                                severity="error" if cur in {"missing", "withdrawn"} else "warn",
                            )
                        )
                    else:
                        if rel_issue := _check_pin_relation(pin, path, line_no, ev_target):
                            add(rel_issue)
                        if pin.kind == "formal":
                            rec = lean_by_id.get(pin.run_id)
                            decl = rec["preview"]["target"]["name"] if rec else pin.locator
                            decl_file = rec["preview"]["target"]["file"] if rec else pin.source_path
                            if formal_issue := _check_lean_declaration(
                                project, snapshot, lean_receipts, decl, path, line_no, lean_cache,
                                decl_file=decl_file, block_id=pin.block_id,
                            ):
                                add(formal_issue)
                        if review_issue := _check_pinned_review(
                            snapshot, lean_by_id, pin, path, line_no, ev_target
                        ):
                            add(review_issue)

            for decl_name in lean_references(raw_line, prose=raw_line, known=qualified_lean):
                formal_issue = _check_lean_declaration(
                    project, snapshot, lean_receipts, decl_name, path, line_no, lean_cache
                )
                if formal_issue is not None:
                    add(formal_issue)

        for line_no, code_line in enumerate(static_text.splitlines(), start=1):
            for match in _DANGEROUS_TEX_RE.finditer(code_line):
                add(
                    _issue(
                        AuditKind.UNSAFE_TEX_DIRECTIVE,
                        path,
                        line_no,
                        match.group(0),
                        "dangerous_tex_directive",
                        "Unsafe TeX directive",
                        severity="error",
                    )
                )
            for pattern in (_INPUT_BRACED_SCAN, _INPUT_BARE_SCAN):
                for match in pattern.finditer(code_line):
                    inc_target = match.group(1).strip()
                    if _input_escape_error(project, inc_target, path, mains, symlinks) is not None:
                        add(
                            _issue(
                                AuditKind.UNSAFE_TEX_DIRECTIVE,
                                path,
                                line_no,
                                inc_target,
                                "outside_project_root",
                                "Include outside project",
                                severity="error",
                            )
                        )
            for match in _CITE_SCAN.finditer(code_line):
                for raw_key in match.group(1).split(","):
                    key = raw_key.strip()
                    if not key or key.startswith("ev:"):
                        continue
                    if key not in bib_keys and key not in bibitem_keys:
                        add(
                            _issue(
                                AuditKind.MISSING_CITATION_KEY,
                                path,
                                line_no,
                                key,
                                "bib_not_read" if bib_partly_read else "missing_bib_key",
                                "Citation not checked" if bib_partly_read else "Missing citation",
                                severity="warn",
                            )
                        )
            for match in _GRAPHICS_SCAN.finditer(code_line):
                target = match.group(1).strip()
                err_code = _figure_exists_or_escape(project, target, path, mains, indexed, symlinks)
                if err_code is not None:
                    add(
                        _issue(
                            AuditKind.MISSING_FIGURE_ASSET,
                            path,
                            line_no,
                            target,
                            err_code,
                            "Path outside project"
                            if err_code == "outside_project_root"
                            else "Missing figure",
                            severity="error",
                        )
                    )

    issues.sort(key=lambda item: (item["file"], item["line"], item["kind"], item["target"]))
    counts = {
        kind.value: sum(1 for item in issues if item["kind"] == kind.value) for kind in AuditKind
    }
    claims = {name: chain[-1].block_id for name, chain in by_eid.items()} | {pin.revision: pin.block_id for pin in pins}
    audited = {path: tex_sources[path] for path in target_paths}
    notices = author_notices(project, owner, snapshot, audited, claims, unchecked)
    status = AuditStatus.ISSUES if issues else AuditStatus.CONSISTENT
    if status is AuditStatus.CONSISTENT and unchecked.wire():
        status = AuditStatus.INCOMPLETE
    return {
        "status": status.value,
        "unchecked": unchecked.wire(),
        "issue_count": len(issues),
        "counts": counts,
        "scanned_files": target_paths,
        "bib_warnings": bib_warnings,
        "issues": issues,
        "notices": notices,
    }
