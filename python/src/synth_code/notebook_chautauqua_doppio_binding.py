"""Bind a Doppio input to the private record of an approved, screened theory check."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict
from pathlib import Path

from .notebook_project import NotebookProject
from .notebook_theory_epistemic import (
    STANDARD_AXIOMS,
    _has_placeholder,
    claim_changed,
    latest_receipt,
)
from .notebook_theory_source import Declaration, TheoryError, module_name, read_sources

__all__ = ("current_binding",)

_DIGEST = re.compile(r"[0-9a-f]{64}")


def current_binding(project: NotebookProject, owner: Path, declaration: Declaration) -> dict:
    """Only the latest check may authorize reuse, including the exact dependencies and policy."""
    from .notebook_theory import _digest, _json, _project_change, _project_receipts

    snapshot = project.read()
    file, name = declaration.file, declaration.name
    record = latest_receipt(_project_receipts(owner, snapshot.project_id), file=file, name=name)
    if (
        not record
        or record.get("status") != "checked"
        or _has_placeholder(record)
        or declaration.kind not in {"theorem", "lemma"}
    ):
        raise TheoryError("a checked theorem is required")
    preview = dict(record["preview"])
    approval = preview.pop("approval_digest", None)
    preview.pop("readiness", None)
    if approval != _digest(_json(preview)) or record.get("receipt_id") != approval:
        raise TheoryError("the approved theory inputs differ")
    target = {**asdict(declaration), "dependencies": list(declaration.dependencies)}
    if preview.get("target") != target or claim_changed(snapshot, preview):
        raise TheoryError("the checked declaration or claim changed")
    sources = read_sources(project.root, file, preview["dependencies"])
    digests = {path: hashlib.sha256(data).hexdigest() for path, data in sources.items()}
    if digests != preview.get("source_digests"):
        raise TheoryError("the checked sources changed")
    if preview.get("lean_project") is not None and _project_change(preview["lean_project"]):
        raise TheoryError("the checked Lean project changed")
    second = record.get("second_kernel")
    if (
        not isinstance(second, dict)
        or second.get("result") != "agreed"
        or not second.get("identity")
        or second["identity"] != preview.get("second_kernel")
        or second.get("theorem_name") != name
        or not all(
            isinstance(second.get(key), str) and _DIGEST.fullmatch(second[key])
            for key in ("statement_sha256", "export_sha256")
        )
    ):
        raise TheoryError("no matching staged kernel export")
    allowed, used = preview.get("allowed_axioms"), record.get("axioms")
    for group in (allowed, used):
        if not isinstance(group, list) or not all(isinstance(value, str) for value in group):
            raise TheoryError("missing checked axiom policy")
    if not set(used) <= set(allowed) <= STANDARD_AXIOMS:
        raise TheoryError("the checked axioms exceed Doppio policy")
    return {
        "theory_receipt_id": approval,
        "kernel_statement_sha256": second["statement_sha256"],
        "staged_export_sha256": second["export_sha256"],
        "module": module_name(preview["module_root"], file),
        "allowed_axioms": allowed,
        "axioms": used,
    }
