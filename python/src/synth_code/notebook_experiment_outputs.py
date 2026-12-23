"""Show a file a cell produced, or keep it in the project as pinned evidence."""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from .limits import LIMITS
from .notebook_cell_outputs import OutputFile, read_output
from .notebook_evidence import EvidenceError, EvidenceStore
from .notebook_evidence_source import COPIED_BYTES_MAX
from .notebook_policy_run import DispatchJournal, RunOutcome, RunState
from .notebook_project import NotebookProject
from .notebook_python_env import RecordedEnvironment

__all__ = ("FIGURE_METHOD", "KEPT_METHOD_PREFIX", "CellOutputError", "CellOutputErrorCode", "handle")

KEPT_METHOD_PREFIX = "reviewed cell output "
FIGURE_METHOD = "reviewed static cell figure"
_SHOW_BYTES_MAX = LIMITS.notebook_experiment_outputs_show_bytes_max
_KEPT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,120}(?:\.[A-Za-z0-9]{1,16}){0,2}")


class CellOutputErrorCode(StrEnum):
    UNKNOWN_ACTION = "unknown_cell_output_action"
    UNKNOWN_RUN = "unknown_cell_run"
    NO_RESULT = "cell_run_has_no_result"
    UNKNOWN_FILE = "unknown_cell_output"
    INVALID_NAME = "invalid_kept_file_name"
    FILE_EXISTS = "kept_file_already_exists"
    TOO_LARGE_TO_SHOW = "cell_output_too_large_to_show"
    INPUT_UNREADABLE = "cell_input_unreadable"
    INPUTS_CHANGED = "cell_inputs_changed"
    UNKNOWN_CLAIM = "unknown_kept_file_claim"
    APPROVAL_STALE = "kept_file_approval_stale"
    COPIED_NOT_PINNED = "kept_file_copied_not_pinned"


class CellOutputError(ValueError):
    """Typed refusal to show or keep a cell's output file."""

    def __init__(self, code: CellOutputErrorCode, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class _KeepRequest:
    """Owner's reviewed choice of a file, its new name and the claim it supports."""

    block_id: str
    author: str
    caption: str
    project_path: str

    @classmethod
    def from_params(cls, params: Mapping[str, object], output: OutputFile) -> _KeepRequest:
        from .notebook_experiment import _text

        name = params["project_path"]
        if not isinstance(name, str) or not _KEPT_NAME.fullmatch(name):
            raise CellOutputError(
                CellOutputErrorCode.INVALID_NAME, "expected a new file name in the project folder"
            )
        if PurePosixPath(name).suffix.lower() != PurePosixPath(output.name).suffix.lower():
            raise CellOutputError(
                CellOutputErrorCode.INVALID_NAME, "kept file must have the output's extension"
            )
        return cls(_text(params["block_id"]), _text(params["author"]), _text(params["caption"]), name)


def _finished_run(journal: DispatchJournal, project_id: str, action_id: str) -> RunOutcome:
    outcome = journal.inspect(project_id, action_id)
    if outcome is None:
        raise CellOutputError(CellOutputErrorCode.UNKNOWN_RUN, "no such cell run")
    if outcome.state != RunState.SUCCEEDED:
        raise CellOutputError(CellOutputErrorCode.NO_RESULT, f"cell run is {outcome.state}")
    return outcome


def _output(outcome: RunOutcome, name: object) -> OutputFile:
    for file in outcome.outputs.files:
        if file.name == name:
            return file
    raise CellOutputError(CellOutputErrorCode.UNKNOWN_FILE, "cell run has no such output file")


def _require_readable_inputs(store: EvidenceStore, inputs: tuple[tuple[str, str], ...]) -> None:
    """Fail before any project write when an input cannot be recorded by digest."""
    for path, _ in inputs:
        try:
            store.measure(path)
        except EvidenceError as exc:
            raise CellOutputError(CellOutputErrorCode.INPUT_UNREADABLE, f"{path}: {exc}") from exc


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Read, preview or keep one retained output. No action here runs a cell."""
    from . import notebook_experiment as exp

    if action not in {"output_read", "output_preview", "output_pin"}:
        raise CellOutputError(CellOutputErrorCode.UNKNOWN_ACTION, "unknown cell output action")
    store = EvidenceStore(project)
    journal = DispatchJournal(owner, project_root=project.root)
    outcome = _finished_run(journal, store.project_id, exp._action(params["action_id"]))
    output = _output(outcome, params["output_name"])
    if action == "output_read":
        if output.size > _SHOW_BYTES_MAX:
            raise CellOutputError(
                CellOutputErrorCode.TOO_LARGE_TO_SHOW, f"limit is {_SHOW_BYTES_MAX} bytes"
            )
        return {**asdict(output), "data": base64.b64encode(read_output(owner, output)).decode("ascii")}

    keep = _KeepRequest.from_params(params, output)
    with closing(exp._connect(owner)) as connection:
        report = exp._report(project, connection, outcome)
    if report["stale"]:
        raise CellOutputError(CellOutputErrorCode.INPUTS_CHANGED, "review a fresh run")
    request = report["request"]
    environment = RecordedEnvironment.from_metadata(request["environment"])
    inputs = tuple((pin["relative_path"], pin["sha256"]) for pin in request["inputs"])
    _require_readable_inputs(store, inputs)
    if keep.block_id not in project.rebuild_index():
        raise CellOutputError(CellOutputErrorCode.UNKNOWN_CLAIM, "no such claim in the project")
    if (project.root / keep.project_path).exists(follow_symlinks=False):
        raise CellOutputError(CellOutputErrorCode.FILE_EXISTS, "choose a new file name")
    basis = {
        "project_id": store.project_id, "project_revision": project.read().revision,
        **asdict(keep), "action_id": outcome.action_id, "output": asdict(output),
        "execution_digest": request["execution_digest"], "environment": environment.to_public(),
    }
    digest = exp._hash(exp._json(basis))
    if action == "output_preview":
        return {"approval_digest": digest, "keep": basis, "copied": output.size <= COPIED_BYTES_MAX}
    if params.get("approval_digest") != digest:
        raise CellOutputError(CellOutputErrorCode.APPROVAL_STALE, "review the current file and claim")

    data = read_output(owner, output)
    try:
        exp._publish_new(project.root, keep.project_path, data)
    except FileExistsError as exc:
        raise CellOutputError(CellOutputErrorCode.FILE_EXISTS, "choose a new file name") from exc
    try:
        pin = store.promote(
            keep.block_id,
            source_path=keep.project_path,
            locator=f"cell:{outcome.action_id}",
            author=keep.author,
            method=_method(output, request["execution_digest"], environment),
            outcome=keep.caption,
            kind="experiment",
            inputs=tuple(path for path, _ in inputs),
            review="owner reviewed",
            run_id=outcome.action_id,
            expected_source_digest=output.sha256,
            expected_project_revision=basis["project_revision"],
            expected_inputs=inputs,
        )
    except EvidenceError as exc:
        raise CellOutputError(
            CellOutputErrorCode.COPIED_NOT_PINNED, f"{keep.project_path} was copied, not pinned: {exc}"
        ) from exc
    return {
        "project_path": keep.project_path,
        "output": asdict(output),
        "evidence": {**asdict(pin), "status": store.status(pin).value},
    }


def _method(output: OutputFile, execution_digest: str, environment: RecordedEnvironment) -> str:
    """Name the run and environment in the pin itself, which travels without the journal."""
    method = (
        f"{KEPT_METHOD_PREFIX}{output.name}, execution {execution_digest}, "
        f"Python {environment.python.partition(' ')[0]}"
    )
    return method if environment.digest is None else f"{method}, environment {environment.digest}"
