"""`synth-code research`: run a research workflow, show its evidence, and open an environment."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import assert_never

from .client import Client
from .limits import LIMITS
from .research_env.package import (
    MAX_PACKAGE_BYTES,
    pack_folder,
    read_package,
    write_package,
)
from .research_env.store import EnvironmentStore
from .research_runs.definition import (
    MAX_WORKFLOW_BYTES,
    STEPS_VIEW,
    Workflow,
    decode_workflow,
)
from .research_runs.document import EvidenceDocument
from .research_runs.errors import ResearchCode, ResearchRefused, Stage
from .research_runs.follow import Follower
from .research_runs.journal import RuntimeJournal
from .research_runs.runner import ResearchRun
from .research_runs.state import RunState
from .research_runs.surfaces import glyph_scene, pill_line, terminal_lines, text_lines
from .research_runs.trials import (
    MAX_TRIALS_BYTES,
    LoopbackTrials,
    RecordedTrials,
    TrialProvider,
)
from .research_runs.views import evidence_documents
from .terminal_output import print_text

__all__ = ("ResearchAction", "Surface", "parsers", "run")

_REDRAW_SECONDS = LIMITS.research_follow_redraw_seconds


class ResearchAction(StrEnum):
    RUN = "run"
    SHOW = "show"
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"
    RETRY = "retry"
    APPROVE = "approve"
    EVALUATOR = "evaluator"
    SELECT = "select"
    PACK = "pack"
    PREVIEW = "preview"
    OPEN = "open"
    ROLLBACK = "rollback"


class Surface(StrEnum):
    TEXT = "text"
    TERMINAL = "terminal"
    PILL = "pill"
    GLYPH = "glyph"
    JSON = "json"


def parsers(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="research_action", required=True)

    def command(action: ResearchAction, text: str, *names: str) -> argparse.ArgumentParser:
        found = actions.add_parser(action.value, help=text)
        for name in names:
            found.add_argument(f"research_{name}", metavar=name)
        return found

    started = command(ResearchAction.RUN, "Start a run, or go on with it", "name")
    source = started.add_mutually_exclusive_group(required=True)
    source.add_argument("--workflow", dest="research_workflow", type=Path, metavar="FILE")
    source.add_argument("--environment", dest="research_environment", metavar="NAME")
    started.add_argument("--provider", dest="research_provider", metavar="URL", help="Trial provider on this computer")
    shown = command(ResearchAction.SHOW, "Show the evidence of a run", "name")
    shown.add_argument("--view", dest="research_view", metavar="VIEW")
    shown.add_argument("--follow", dest="research_follow", action="store_true", help="Redraw until the run ends")
    for item in (started, shown):
        item.add_argument("--as", dest="research_surface", choices=list(Surface), type=Surface, default=Surface.TERMINAL)
        item.add_argument("--width", dest="research_width", type=int, default=84, metavar="COLUMNS")
    command(ResearchAction.PAUSE, "Pause a run", "name")
    command(ResearchAction.RESUME, "Resume a paused run", "name")
    command(ResearchAction.CANCEL, "Cancel a run", "name")
    command(ResearchAction.RETRY, "Run the failed trials of a step again", "name", "step")
    command(ResearchAction.APPROVE, "Approve the total spend of a run", "name", "dollars")
    judged = command(ResearchAction.EVALUATOR, "Judge the same trials another way", "name", "id")
    judged.add_argument("--evaluator-version", dest="research_version", type=int, default=1)
    judged.add_argument("--confidence", dest="research_confidence", type=float, default=0.95)
    chosen = command(ResearchAction.SELECT, "Select a row in a view", "name", "view")
    chosen.add_argument("research_row", metavar="row", nargs="?")
    command(ResearchAction.PACK, "Write an environment file", "folder", "file")
    command(ResearchAction.PREVIEW, "Show what an environment file would change", "file")
    opened = command(ResearchAction.OPEN, "Open an environment file in this project", "file")
    opened.add_argument("--approve", dest="research_digest", required=True, metavar="DIGEST")
    command(ResearchAction.ROLLBACK, "Use the version before this one", "environment")


def _read(path: Path, most: int, stage: Stage) -> bytes:
    try:
        with path.open("rb") as stream:
            raw = stream.read(most + 1)
    except OSError as error:
        raise ResearchRefused(ResearchCode.FILE_UNREADABLE, stage, f"{path.name}: {error.strerror}") from error
    if len(raw) > most:
        raise ResearchRefused(ResearchCode.FILE_TOO_LARGE, stage, f"{path.name} is over {most} bytes")
    return raw


def _workflow(args: Mapping[str, object], workspace: Path) -> tuple[Workflow, TrialProvider]:
    url = args["research_provider"]
    if args["research_environment"] is not None:
        held = EnvironmentStore(workspace).current(str(args["research_environment"]))
        return held.workflow, held.trials if url is None else LoopbackTrials(str(url))
    path = Path(str(args["research_workflow"]))
    workflow = decode_workflow(_read(path, MAX_WORKFLOW_BYTES, Stage.DECODE))
    if url is not None:
        return workflow, LoopbackTrials(str(url))
    if workflow.dataset is None or workflow.dataset_sha256 is None:
        raise ResearchRefused(ResearchCode.FIELD_MISSING, Stage.ADMIT, "the workflow names no recorded trials")
    if Path(workflow.dataset).name != workflow.dataset:
        raise ResearchRefused(ResearchCode.ENVIRONMENT_PATH, Stage.ADMIT, "the trials file is beside its workflow")
    raw = _read(path.parent / workflow.dataset, MAX_TRIALS_BYTES, Stage.ADMIT)
    return workflow, RecordedTrials(raw, workflow.dataset_sha256, workflow.cohort)


def _drawn(found: EvidenceDocument, surface: Surface, width: int) -> str:
    match surface:
        case Surface.TERMINAL:
            return "\n".join(line.text for line in terminal_lines(found, width))
        case Surface.TEXT:
            return "\n".join(text_lines(found))
        case Surface.PILL:
            return pill_line(found).text
        case Surface.GLYPH:
            return json.dumps(glyph_scene(found))
        case Surface.JSON:
            return json.dumps(found.wire())
        case _:
            assert_never(surface)


def _shown(state: RunState, client: Client, args: Mapping[str, object], view: str | None) -> str:
    documents = evidence_documents(state, client.run, str(args["research_name"]), datetime.now(UTC))
    found = [item for item in documents if view is None or item.view == view]
    if not found:
        raise ResearchRefused(ResearchCode.VIEW_MISSING, Stage.VIEW, f"the run has no view {view}")
    surface = Surface(args["research_surface"])
    joint = "\n" if surface in (Surface.JSON, Surface.GLYPH, Surface.PILL) else "\n\n"
    return joint.join(_drawn(item, surface, max(24, int(str(args["research_width"])))) for item in found)


def _followed(held: ResearchRun, client: Client, name: str, view: str | None) -> str:
    """Redraw in place when the evidence, its age or the width changes. It holds nothing open when it ends."""
    follower, drawn = Follower(held.state, client.run, name, view), ""
    while True:
        text = "\n".join(line.text for line in follower.frame(datetime.now(UTC), shutil.get_terminal_size().columns))
        if follower.ended:
            return text
        if text != drawn:
            sys.stdout.write("\x1b[H\x1b[2J")
            print_text(text)
            sys.stdout.flush()
            drawn = text
        time.sleep(_REDRAW_SECONDS)


def _dollars(text: str) -> int:
    """Whole microdollars, read as decimal text so that no amount is rounded."""
    whole, _, part = text.partition(".")
    if not (whole.isascii() and whole.isdigit() and len(whole) <= 6 and len(part) <= 6
            and (not part or part.isascii() and part.isdigit())):
        raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.ADMIT, "an amount is dollars such as 0.25")
    return int(whole) * 1_000_000 + int(part.ljust(6, "0"))


def _line(state: RunState, client: Client, name: str) -> str:
    """The run's own pill: the state after a control, in the words every surface uses."""
    return next(pill_line(item).text for item in evidence_documents(state, client.run, name, datetime.now(UTC))
                if item.view == STEPS_VIEW)


def run(client: Client, workspace: Path, args: Mapping[str, object]) -> str:
    action = ResearchAction(str(args["research_action"]))
    if action in (ResearchAction.PACK, ResearchAction.PREVIEW, ResearchAction.OPEN, ResearchAction.ROLLBACK):
        return _environment(action, workspace, args)
    name = str(args["research_name"])
    held = ResearchRun(RuntimeJournal(client, name))
    match action:
        case ResearchAction.RUN:
            workflow, provider = _workflow(args, workspace)
            held.open(workflow, provider)
            return _shown(held.advance(provider), client, args, None)
        case ResearchAction.SHOW:
            view = None if args["research_view"] is None else str(args["research_view"])
            return _followed(held, client, name, view) if args["research_follow"] else (
                _shown(held.state(), client, args, view))
        case ResearchAction.PAUSE:
            state = held.pause()
        case ResearchAction.RESUME:
            state = held.resume()
        case ResearchAction.CANCEL:
            state = held.cancel()
        case ResearchAction.RETRY:
            state = held.retry(str(args["research_step"]))
        case ResearchAction.APPROVE:
            state = held.approve(_dollars(str(args["research_dollars"])))
        case ResearchAction.EVALUATOR:
            state = held.use_evaluator({"id": args["research_id"], "version": args["research_version"],
                                        "confidence": args["research_confidence"]})
        case ResearchAction.SELECT:
            row = args["research_row"]
            state = held.select(str(args["research_view"]), None if row is None else str(row))
        case _:
            raise AssertionError(f"{action} is an environment command")
    return _line(state, client, name)


def _environment(action: ResearchAction, workspace: Path, args: Mapping[str, object]) -> str:
    store = EnvironmentStore(workspace)
    match action:
        case ResearchAction.PACK:
            found = pack_folder(Path(str(args["research_folder"])))
            target = Path(str(args["research_file"]))
            try:
                handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except OSError as error:
                raise ResearchRefused(ResearchCode.FILE_UNREADABLE, Stage.PACK,
                                      f"{target.name}: {error.strerror}") from error
            with os.fdopen(handle, "wb") as stream:
                stream.write(write_package(found))
            return f"{found.title} {found.version}\nDigest: {found.digest}"
        case ResearchAction.PREVIEW:
            raw = _read(Path(str(args["research_file"])), MAX_PACKAGE_BYTES, Stage.OPEN)
            return "\n".join(store.preview(read_package(raw)).lines())
        case ResearchAction.OPEN:
            raw = _read(Path(str(args["research_file"])), MAX_PACKAGE_BYTES, Stage.OPEN)
            shown = store.open(read_package(raw), str(args["research_digest"]))
            return f"{shown.title} {shown.version} opened"
        case ResearchAction.ROLLBACK:
            back = store.rollback(str(args["research_environment"]))
            return f"{back.title} {back.version} in use"
        case _:
            raise AssertionError(f"{action} is a run command")
