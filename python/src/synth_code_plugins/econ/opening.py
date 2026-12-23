"""What `synth-code econ` opens. Every refusal comes before the first byte is written."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from synth_code.client import Client
from synth_code.session_command import session_command

from synth_code_plugins._sdk.backend_environment import UV_MISSING, UV_STEP

from .backend.synth_econ_archive import import_result
from .backend.synth_econ_project import ID, EconError, Project
from .library import select
from .studio import check_slots, launch
from .workspace import intake, participants

__all__ = ["Folder", "OpenRefusal", "OpenRefused", "Request", "choose", "look", "not_on", "open_studio", "ready"]

# What a start that stopped early can leave. A folder with anything else is the person's own.
_STARTED = frozenset({"blobs", ".lock"})


class Folder(StrEnum):
    """What a path given to `synth-code econ` holds now."""

    MISSING = "missing"
    EMPTY = "empty"
    PROJECT = "project"
    UNFINISHED = "unfinished"  # A start stopped before anything the person typed was saved.
    OTHER_FILES = "other_files"
    NOT_A_FOLDER = "not_a_folder"


class OpenRefusal(StrEnum):
    ECON_OFF = "econ_off"
    NOT_INSTALLED = "econ_not_installed"
    UV_MISSING = "econ_uv_missing"
    PROJECT_REQUIRED = "econ_project_required"
    PROJECT_EXISTS = "econ_project_exists"
    PROJECT_MISSING = "econ_project_missing"
    PROJECT_UNFINISHED = "econ_project_unfinished"
    NOT_A_PROJECT = "econ_not_a_project"
    FOLDER_IN_USE = "econ_folder_in_use"
    PARENT_MISSING = "econ_parent_missing"
    NAME_INVALID = "econ_name_invalid"
    WORKSPACE_INSIDE = "econ_workspace_inside"
    RESULT_WITH_NEW = "econ_result_with_new"
    PROGRAM_MISSING = "econ_program_missing"


class OpenRefused(EconError):
    """`synth-code econ` opened nothing and changed nothing."""

    def __init__(self, code: OpenRefusal, words: str) -> None:
        super().__init__(words)
        self.code = code


@dataclass(frozen=True, slots=True)
class Request:
    """One `synth-code econ` as it was typed. `question` is the text after --new."""

    project: Path | None
    question: str | None
    manifest_sha256: str | None
    actor: str
    collaborator: Path | None
    grader: Path | None
    reader: bool
    open_browser: bool


def look(path: Path) -> Folder:
    """Name what the resolved PATH holds. Reads only."""
    if not path.exists():
        return Folder.MISSING
    if not path.is_dir():
        return Folder.NOT_A_FOLDER
    names = {entry.name for entry in path.iterdir()}
    if not names:
        return Folder.EMPTY
    if "project.json" in names:
        return Folder.PROJECT if _is_project(path) else Folder.OTHER_FILES
    blobs = path / "blobs"
    if names <= _STARTED and (not blobs.exists() or not any(blobs.iterdir())):
        return Folder.UNFINISHED
    return Folder.OTHER_FILES


def _is_project(path: Path) -> bool:
    try:
        Project(path).read()
    except (json.JSONDecodeError, UnicodeDecodeError, EconError):
        return False
    return True


def not_on(status: Mapping[str, object], enable: str) -> OpenRefused | None:
    """Why STATUS keeps the studio closed, with ENABLE as the command that opens it."""
    if status.get("status") == "awaiting_environment":
        cause = status.get("error")
        if isinstance(cause, Mapping) and cause.get("code") == UV_MISSING:
            return OpenRefused(OpenRefusal.UV_MISSING, f"Econ is approved but not installed: uv is missing. {UV_STEP}")
        return OpenRefused(OpenRefusal.NOT_INSTALLED, f"Econ is approved but not installed. Install it: {enable}")
    if status["enabled"] is not True:
        return OpenRefused(OpenRefusal.ECON_OFF, f"Econ is off in this project. Turn it on: {enable}")
    return None


def ready(client: Client, workspace: Path) -> None:
    """Refuse unless Econ is on in this run and its four panels have room."""
    from synth_code.plugin_commands import run as plugin_command

    status = plugin_command(client, workspace, plugin_action="status", pack="econ")
    refusal = not_on(status, session_command(client, workspace, "plugins", "enable", "econ"))
    if refusal is not None:
        raise refusal
    check_slots(client)


def _programs(request: Request) -> None:
    for option, program in (("--collaborator", request.collaborator), ("--grader", request.grader)):
        if program is not None and not (program.is_file() and os.access(program, os.X_OK)):
            raise OpenRefused(OpenRefusal.PROGRAM_MISSING, f"{option}: {program} is not a program.")
    participants(request.actor, request.collaborator, request.grader)


def choose(client: Client, workspace: Path, typed: Path, question: str | None, actor: str) -> Project:
    """The project at TYPED. Only a new one, or one whose start stopped early, is written."""
    path = typed.resolve()
    if workspace.resolve().is_relative_to(path):
        raise OpenRefused(
            OpenRefusal.WORKSPACE_INSIDE,
            f"{path} contains the folder you work in. Name another folder for the Econ project.",
        )
    if question is None:
        return _existing(path)
    return _new(path, question, actor, session_command(client, workspace, "econ", str(typed)))


def _existing(path: Path) -> Project:
    match look(path):
        case Folder.PROJECT:
            return Project(path)
        case Folder.MISSING:
            raise OpenRefused(
                OpenRefusal.PROJECT_MISSING, f"No Econ project at {path}. Start one with --new and a question."
            )
        case Folder.EMPTY | Folder.UNFINISHED:
            raise OpenRefused(
                OpenRefusal.PROJECT_UNFINISHED,
                f"{path} has no question yet. Start it with --new and a question.",
            )
        case Folder.OTHER_FILES | Folder.NOT_A_FOLDER:
            raise OpenRefused(OpenRefusal.NOT_A_PROJECT, f"{path} is not an Econ project.")


def _new(path: Path, question: str, actor: str, reopen: str) -> Project:
    match look(path):
        case Folder.PROJECT:
            return _same_question(Project(path), question, reopen)
        case Folder.OTHER_FILES | Folder.NOT_A_FOLDER:
            raise OpenRefused(
                OpenRefusal.FOLDER_IN_USE, f"{path} already holds something else. Name a new folder."
            )
        case Folder.MISSING if not path.parent.is_dir():
            raise OpenRefused(OpenRefusal.PARENT_MISSING, f"No folder at {path.parent}.")
        case Folder.MISSING | Folder.EMPTY | Folder.UNFINISHED as found:
            if ID.fullmatch(path.name) is None:
                raise OpenRefused(
                    OpenRefusal.NAME_INVALID,
                    f'"{path.name}" cannot name a project. '
                    "Use up to 64 letters, digits, hyphens or underscores.",
                )
            if found is Folder.UNFINISHED:
                _clear_unfinished(path)
            return intake(path, actor, question)


def _same_question(project: Project, question: str, reopen: str) -> Project:
    """The same --new again opens what the first one made; another question never replaces it."""
    state = project.read()
    if state["question"] != question:
        raise OpenRefused(
            OpenRefusal.PROJECT_EXISTS,
            f'This project exists: "{state["question"]}". Open it without --new: {reopen}',
        )
    if not state["artifacts"]:
        project.put_bytes("source", question.encode(), state["author"], expected=state["revision"])
    return project


def _clear_unfinished(path: Path) -> None:
    """Empty a folder that `look` found UNFINISHED. `rmdir` refuses if it has filled since."""
    if (path / "blobs").exists():
        (path / "blobs").rmdir()
    (path / ".lock").unlink(missing_ok=True)


def open_studio(client: Client, workspace: Path, request: Request) -> None:
    """Check the session and what was typed, then find or start the project, then show it."""
    native = not request.reader and sys.stdin.isatty() and sys.stdout.isatty()
    if request.manifest_sha256 and (request.project is None or request.question is not None):
        raise OpenRefused(OpenRefusal.RESULT_WITH_NEW, "--manifest-sha256 needs a result folder, without --new.")
    if request.project is None and (request.question is not None or not native):
        raise OpenRefused(OpenRefusal.PROJECT_REQUIRED, "Name a folder for the Econ project.")
    _programs(request)
    ready(client, workspace)
    if request.manifest_sha256:
        project = import_result(request.project, client.state / "econ-projects", request.manifest_sha256)
    elif request.project is None:
        project = select(client.state, request.actor)
        if project is None:
            return
    else:
        project = choose(client, workspace, request.project, request.question, request.actor)
    launch(
        project,
        state=client.state,
        workspace=workspace,
        run=client.run,
        open_browser=request.open_browser,
        native=native,
        actor=request.actor,
        agent=request.collaborator,
        grader=request.grader,
    )
