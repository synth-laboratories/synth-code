"""Offline case-bundle importer for Research Workflow DAGs.

Inspects an existing local case directory, safely links or copies allowlisted local artifacts by
SHA-256 without invoking any solver or network, creates the workflow DAG, syncs live bindings,
and reports exact remaining work and next unmet gate.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from itertools import count
from pathlib import Path, PurePosixPath
from typing import Any

from synth_code.credential_files import project_credential
from synth_code.limits import LIMITS
from synth_code.notebook_paper_prism import INSTRUCTION_FILES
from synth_code.notebook_policy import PolicyError, _path_parts
from synth_code.notebook_project import NotebookProject
from synth_code.notebook_theory_source import TheoryError, declarations
from synth_code.notebook_workflow_bind import BindingKind, bind_stage, sync_workflow
from synth_code.notebook_workflow_dag import (
    StageState,
    WorkflowError,
    WorkflowTemplate,
    advance_stage,
    create_workflow,
    remaining_work,
)

__all__ = ("import_case_bundle",)

_MAX_SCAN_FILES = LIMITS.notebook_workflow_case_files_max
_MAX_FILE_BYTES = LIMITS.notebook_workflow_case_file_bytes_max
_ALLOWED_SUFFIXES = frozenset(
    {".md", ".tex", ".bib", ".lean", ".json", ".csv", ".txt", ".png", ".pdf", ".svg", ".zip"}
)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_QUESTION_NAMES = ("question.md", "prompt.md", "problem.md")
_NOVELTY_NAMES = ("novelty.md", "prior_art.md", "literature.md")
_ARGUMENT_NAMES = ("argument.md", "proof.md", "nl_proof.md", "summary.md")
_TARGET_LEAN_NAMES = ("Challenge.lean", "Target.lean", "Statement.lean")
_SOLUTION_LEAN_NAMES = ("Solution.lean", "Refit.lean", "Proof.lean")
_MANUSCRIPT_NAMES = ("manuscript.tex", "paper.tex", "main.tex")
_EXPERIMENT_NAMES = ("candidate.json", "comparison.json", "results.json")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_read_regular(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkflowError("unsafe_path", f"expected regular file: {path.name}")
        if info.st_size > _MAX_FILE_BYTES:
            raise WorkflowError("artifact_too_large", f"file exceeds size cap: {path.name}")
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            data = stream.read(_MAX_FILE_BYTES + 1)
        if len(data) > _MAX_FILE_BYTES:
            raise WorkflowError("artifact_too_large", f"file exceeds size cap: {path.name}")
        return data
    except OSError as exc:
        raise WorkflowError("unsafe_path", f"cannot read file {path.name}") from exc
    finally:
        os.close(descriptor)


def _resolve_case_dir(project: NotebookProject, case_dir: str | Path) -> Path:
    raw = Path(case_dir) if isinstance(case_dir, str) else case_dir
    if not str(raw).strip():
        raise WorkflowError("invalid_case_dir", "case_dir must be non-empty")
    if not raw.is_absolute():
        try:
            _path_parts(raw.as_posix(), root_allowed=True)
        except PolicyError as exc:
            raise WorkflowError("unsafe_path", f"unsafe relative case_dir {case_dir!r}") from exc
        resolved = (project.root / raw).resolve(strict=True)
        if not resolved.is_relative_to(project.root.resolve(strict=True)):
            raise WorkflowError("unsafe_path", "case_dir escapes project root")
    else:
        resolved = raw.resolve(strict=True)
    info = resolved.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise WorkflowError("invalid_case_dir", f"case_dir is not a directory: {case_dir}")
    return resolved


def _collect_local_files(project: NotebookProject, case_path: Path) -> dict[str, tuple[str, str]]:
    """Return mapping `{filename: (project_relative_path, sha256)}` for allowlisted regular files."""
    project_root = project.root.resolve(strict=True)
    inside_project = case_path.is_relative_to(project_root)
    read: dict[str, bytes] = {}
    entries = sorted(case_path.iterdir(), key=lambda p: p.name)
    if len(entries) > _MAX_SCAN_FILES * 4:
        entries = entries[: _MAX_SCAN_FILES * 4]
    for entry in entries:
        if len(read) >= _MAX_SCAN_FILES:
            break
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file():
            continue
        if entry.suffix.lower() not in _ALLOWED_SUFFIXES:
            continue
        if entry.name.casefold() in INSTRUCTION_FILES:
            continue
        if project_credential(case_path, entry.name) is not None:
            continue
        read[entry.name] = _safe_read_regular(entry)
    folder = case_path.relative_to(project_root).as_posix() if inside_project else _copied(project_root, case_path.name, read)
    return {name: (PurePosixPath(folder, name).as_posix(), _sha256(data)) for name, data in read.items()}


def _copied(root: Path, case_name: str, files: dict[str, bytes]) -> str:
    """The project folder that holds these files. A folder that the owner changed since is left as it is."""
    slug = _SLUG_RE.sub("-", case_name).strip("-.") or "case"
    parent = root / "imported_cases"
    if parent.is_symlink():
        raise WorkflowError("unsafe_path", "imported_cases is a link")
    for number in count(1):
        folder = parent / (slug if number == 1 else f"{slug}-{number}")
        relative = folder.relative_to(root).as_posix()
        if not folder.exists() and not folder.is_symlink():
            folder.mkdir(parents=True)
            for name, data in files.items():
                with (folder / name).open("xb") as stream:
                    stream.write(data)
            return relative
        if not folder.is_symlink() and all(_holds(folder / name, data) for name, data in files.items()):
            return relative
    raise AssertionError("count() does not end")


def _holds(path: Path, data: bytes) -> bool:
    return path.is_file() and not path.is_symlink() and path.read_bytes() == data


def _first_match(files: dict[str, tuple[str, str]], names: tuple[str, ...]) -> tuple[str, str, str] | None:
    for name in names:
        if name in files:
            rel, digest = files[name]
            return name, rel, digest
    return None


def _primary_theorem(project: NotebookProject, rel_path: str) -> str | None:
    try:
        raw = _safe_read_regular(project.root / rel_path)
        decls = declarations(rel_path, raw)
    except (TheoryError, WorkflowError, OSError):
        return None
    for decl in decls:
        if decl.kind in {"theorem", "lemma"}:
            return decl.name
    return decls[0].name if decls else None


def import_case_bundle(
    project: NotebookProject,
    owner: Path,
    case_dir: str | Path,
    *,
    template: WorkflowTemplate | str = WorkflowTemplate.ECON_THEORY,
    title: str | None = None,
    actor: str = "import:bundle",
) -> dict[str, Any]:
    """Import an existing local case directory into a live workflow DAG."""
    case_path = _resolve_case_dir(project, case_dir)
    resolved_template = WorkflowTemplate(template)
    if resolved_template is WorkflowTemplate.CUSTOM:
        raise WorkflowError("invalid_template", "import_case_bundle requires a built-in template")

    files = _collect_local_files(project, case_path)
    wf_title = (title or case_path.name).strip() or "Imported case"
    workflow = create_workflow(
        project,
        owner,
        title=wf_title,
        template=resolved_template,
        description=f"Imported offline from {case_path.name}",
    )
    wf_id = workflow["workflow_id"]
    stages = workflow["stages"]
    imported: dict[str, dict[str, str]] = {
        name: {"path": rel, "sha256": digest} for name, (rel, digest) in sorted(files.items())
    }
    bound_stages: list[str] = []

    def _bind_and_pass(stage_id: str, match: tuple[str, str, str] | None, *, allow_pass: bool = True) -> None:
        nonlocal workflow
        if match is None or stage_id not in stages:
            return
        name, rel, digest = match
        workflow, _ = bind_stage(project, owner, wf_id, stage_id=stage_id, kind=BindingKind.FILE, target=rel)
        bound_stages.append(stage_id)
        if allow_pass:
            deps_done = all(workflow["stages"][d]["state"] in {"passed", "skipped"} for d in workflow["stages"][stage_id]["depends_on"])
            if deps_done:
                workflow, _ = advance_stage(
                    project,
                    owner,
                    wf_id,
                    stage_id=stage_id,
                    state=StageState.PASSED,
                    actor=actor,
                    artifact_sha256=digest,
                    verdict_note=f"Imported {name}",
                    evidence_ref=rel,
                )

    _bind_and_pass("question_scope", _first_match(files, _QUESTION_NAMES))
    _bind_and_pass("novelty_review", _first_match(files, _NOVELTY_NAMES), allow_pass=False)
    _bind_and_pass("nl_argument", _first_match(files, _ARGUMENT_NAMES))

    target_lean = _first_match(files, _TARGET_LEAN_NAMES)
    if target_lean is not None and "statement_lock" in stages:
        _, rel, _ = target_lean
        thm = _primary_theorem(project, rel)
        kind = BindingKind.THEORY if thm else BindingKind.FILE
        target_ref = f"{rel}#{thm}" if thm else rel
        workflow, _ = bind_stage(project, owner, wf_id, stage_id="statement_lock", kind=kind, target=target_ref)
        bound_stages.append("statement_lock")

    sol_lean = _first_match(files, _SOLUTION_LEAN_NAMES)
    if sol_lean is None:
        other_leans = [
            (n, rel, dig)
            for n, (rel, dig) in sorted(files.items())
            if n.endswith(".lean") and n not in _TARGET_LEAN_NAMES and n != "Model.lean"
        ]
        sol_lean = other_leans[0] if other_leans else None
    if sol_lean is not None:
        _, rel, _ = sol_lean
        thm = _primary_theorem(project, rel)
        kind = BindingKind.THEORY if thm else BindingKind.FILE
        target_ref = f"{rel}#{thm}" if thm else rel
        for sid in ("lean_formalize", "offline_verify", "correspondence_audit"):
            if sid in stages:
                workflow, _ = bind_stage(project, owner, wf_id, stage_id=sid, kind=kind, target=target_ref)
                bound_stages.append(sid)

    tex_match = _first_match(files, _MANUSCRIPT_NAMES)
    if tex_match is not None and "manuscript_writeup" in stages:
        _, rel, _ = tex_match
        workflow, _ = bind_stage(project, owner, wf_id, stage_id="manuscript_writeup", kind=BindingKind.FILE, target=rel)
        bound_stages.append("manuscript_writeup")

    exp_match = _first_match(files, _EXPERIMENT_NAMES)
    if exp_match is not None and "experiment_run" in stages:
        _, rel, _ = exp_match
        workflow, _ = bind_stage(
            project, owner, wf_id, stage_id="experiment_run", kind=BindingKind.EXPERIMENT, target=rel
        )
        bound_stages.append("experiment_run")

    workflow, changes = sync_workflow(project, owner, wf_id)
    rem = remaining_work(workflow)
    return {
        "workflow": workflow,
        "remaining": rem,
        "imported_artifacts": imported,
        "bound_stages": sorted(set(bound_stages)),
        "changes": changes,
    }
