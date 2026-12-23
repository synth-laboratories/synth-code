"""Import one recorded Harbor trial as a whole: a refusal leaves the bundle as it was."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .synth_econ_trace import (
    Coverage,
    EconTraceStore,
    GapKind,
    GapRecord,
    TraceParent,
    TraceRun,
    TraceValidationError,
    ValidationReport,
    Visibility,
    validate_trace_bundle,
)
from .synth_econ_trace_harbor import import_harbor_trial
from .synth_econ_trace_lineage import Lineage, Root, lineage_receipt

__all__ = ["ImportedTrial", "import_trial"]

_QUESTION_FILES = ("instruction.md", "agent/instruction.md", "agent/prompt.md", "task.toml")
_NO_QUESTION = "The question text is not in this trial."


@dataclass(frozen=True, slots=True)
class ImportedTrial:
    run: TraceRun
    report: ValidationReport


def _question_file(trial: Path) -> Path | None:
    for name in _QUESTION_FILES:
        path = trial / name
        if path.is_file() and not path.is_symlink() and path.stat().st_size:
            return path
    return None


def problem_of(trial: Path) -> str:
    """The task name Harbor recorded, or the trial folder's name."""
    path = trial / "result.json"
    if path.is_file() and not path.is_symlink():
        try:
            result = json.loads(path.read_bytes())
        except (ValueError, RecursionError):
            return trial.name
        if type(result) is dict:
            for key in ("problem", "task_name", "task_id", "id"):
                value = result.get(key)
                if type(value) is str and value.strip():
                    return value.strip()
    return trial.name


def _fill(
    store: EconTraceStore, trial: Path, *, run_id: str, stage: str, lineage: Lineage, complete: bool
) -> TraceRun:
    receipts: list[str] = []
    if not isinstance(lineage, Root):
        receipts.append(store.put_json(lineage_receipt(lineage, question=store.question)))
        if lineage.directions is not None:
            store.objects.verify(lineage.directions)
            receipts.append(lineage.directions)
    return import_harbor_trial(
        trial,
        store,
        run_id=run_id,
        stage=stage,
        kind=lineage.kind.value,
        parents=[TraceParent(**parent.to_dict()) for parent in lineage.parents],
        extra_evidence=receipts,
        require_complete=complete,
    )


def import_trial(
    trial: Path,
    bundle: Path,
    *,
    problem: str | None = None,
    run_id: str | None = None,
    stage: str = "discovery",
    lineage: Lineage | None = None,
    directions: bytes | None = None,
    complete: bool = False,
) -> ImportedTrial:
    """Import ``trial`` into a new bundle, or append it to an existing one, and validate the result."""
    if not trial.is_dir() or trial.is_symlink():
        raise TraceValidationError("missing_trial_dir", f"not a trial folder: {trial}")
    lineage = lineage if lineage is not None else Root()
    run_id = run_id if run_id is not None else f"harbor-{trial.name}"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    staged = bundle.parent / f".{bundle.name}.importing-{uuid4().hex}"
    appending = (bundle / "manifest.json").exists()
    if bundle.exists() and not appending and any(bundle.iterdir()):
        raise TraceValidationError("bundle_folder_in_use", f"not empty and not a bundle: {bundle}")
    try:
        if appending:
            shutil.copytree(bundle, staged, symlinks=True)
            store = EconTraceStore.open(staged)
        else:
            question = _question_file(trial)
            gaps = () if question is not None else (
                GapRecord(kind=GapKind.MISSING.value, description=_NO_QUESTION, affected_stage=stage),
            )
            store = EconTraceStore.create(
                staged,
                problem=problem or problem_of(trial),
                question=question if question is not None else _NO_QUESTION,
                coverage=(Coverage.PARTIAL if gaps else Coverage.COMPLETE).value,
                visibility=Visibility.PRIVATE.value,
                gaps=gaps,
            )
        if directions is not None:
            store.put_bytes(directions)
        run = _fill(store, trial, run_id=run_id, stage=stage, lineage=lineage, complete=complete)
        report = validate_trace_bundle(staged)
        _replace_folder(staged, bundle)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    return ImportedTrial(run, report)


def _replace_folder(staged: Path, bundle: Path) -> None:
    """Swap the finished folder in. The old one is removed only after the new one is in place."""
    old = bundle.parent / f".{bundle.name}.replaced-{uuid4().hex}"
    had_bundle = bundle.exists()
    if had_bundle:
        os.rename(bundle, old)
    try:
        os.rename(staged, bundle)
    except OSError:
        if had_bundle:
            os.rename(old, bundle)
        raise
    if had_bundle:
        shutil.rmtree(old)
