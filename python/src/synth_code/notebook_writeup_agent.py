"""What a coding agent may do with a write-up: ask for the draft, and ask what is wrong with a page (SUB-315).

Both only read. A new wording goes through ``notebook_propose_edit`` like any other edit, where the
rewrite check refuses a changed number, comparison or strength. Creating, accepting and sharing
stay with a person.

Authority: an agent of the folder the research record belongs to may read that record's draft with
the owner's read grant. The check of a page also needs every block of the page in that grant.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from . import notebook_access as access
from . import notebook_writeup as writeup
from .notebook_project import NotebookProject
from .notebook_tool_host import DraftReviewer, NotebookTool, ToolHost
from .notebook_workspace import CodeFolder, source_project
from .notebook_writeup_check import FindingCode
from .notebook_writeup_page import writeup_page
from .notebook_writeup_record import WriteupError
from .notebook_writeup_review import WriteupReviewError

__all__ = ("WRITEUP_TOOLS", "DraftReviewer", "WriteupTool", "WriteupToolError", "WriteupToolName", "writeup_tools")


class WriteupToolName(StrEnum):
    DRAFT = "notebook_writeup_draft"
    CHECK = "notebook_writeup_check"


class WriteupToolRefusal(StrEnum):
    OTHER_FOLDER = "notebook_writeup_other_folder"
    PAGE_NOT_SHARED = "notebook_writeup_page_not_shared"


class WriteupToolError(ValueError):
    """A refusal an agent sees: its own code, or the code the write-up itself gave a person."""

    def __init__(self, code: str, detail: str) -> None:
        self.code, self.detail = str(code), detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class WriteupTool:
    name: WriteupToolName
    description: str
    input_schema: Mapping[str, object]


def _schema(required: tuple[str, ...], **properties: object) -> dict[str, object]:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_ID = {"type": "string", "maxLength": 128}
_NOT_ON_PAGE = "evidence against a claim is not on this page"
WRITEUP_TOOLS: tuple[WriteupTool, ...] = (
    WriteupTool(
        WriteupToolName.DRAFT,
        "Draft a write-up from this folder's research record: each sentence with its files and the place of each "
        "number, the claims left out with a reason, how many stand on notebook pages not shared with you, and Advisor's review or why there is none. Nothing is written. "
        "question_id is needed when the record has several open questions.",
        _schema((), question_id=_ID),
    ),
    WriteupTool(
        WriteupToolName.CHECK,
        "Check a shared write-up page before it is published: private names, local paths, numbers without a source, "
        "sentences out of date. Each finding names its block. Propose a new wording with notebook_propose_edit.",
        _schema(("page_id",), page_id=_ID),
    ),
)


def _folder(host: ToolHost, project: NotebookProject | CodeFolder) -> NotebookProject | CodeFolder:
    """The project whose record the agent's own folder holds, or a refusal."""
    if isinstance(project, NotebookProject):
        project = source_project(project, host.binding.owner)
    if host.workspace is None or host.workspace.resolve() != project.root.resolve():
        raise WriteupToolError(WriteupToolRefusal.OTHER_FOLDER, "the research record belongs to another folder")
    return project


def _asked(work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return work()
    except (WriteupError, WriteupReviewError) as exc:
        raise WriteupToolError(exc.code, f"{exc.stage}: {exc.cause}") from exc


def _without_private(view: dict[str, Any], shared: Callable[[str], bool]) -> dict[str, Any]:
    """What is private, or stands on a notebook page this agent was not given, is counted and never quoted."""

    def given(item: Mapping[str, Any]) -> bool:
        return item["notebook_block"] is None or shared(item["notebook_block"])

    public = [item for item in view["left_out"] if not item["private"]]
    sentences, left_out = [s for s in view["sentences"] if given(s)], [item for item in public if given(item)]
    return {
        **view, "sentences": sentences, "left_out": left_out,
        "private_left_out": len(view["left_out"]) - len(public),
        "notebook_not_shared": len(view["sentences"]) - len(sentences) + len(public) - len(left_out),
    }


def _shared(host: ToolHost, project: NotebookProject | CodeFolder, block_id: str) -> bool:
    binding = host.binding
    try:
        access.check_grant(project, binding.owner, binding.agent_id, binding.grant_id, "read", block_id)
    except access.AccessError:
        return False
    return True


def _draft(host: ToolHost, project: NotebookProject | CodeFolder, question_id: str | None) -> dict[str, Any]:
    folder, owner = _folder(host, project), host.binding.owner
    params = {} if question_id is None else {"question_id": question_id}
    if host.reviewer is not None:
        host.reviewer(writeup.review_request(folder, owner, question_id), owner)
    view = writeup.handle(folder, owner, "preview", params)
    return _without_private(view, lambda block_id: _shared(host, project, block_id))


def _check(host: ToolHost, project: NotebookProject | CodeFolder, page_id: str) -> dict[str, Any]:
    folder, binding = _folder(host, project), host.binding
    page = writeup_page(folder.read(), page_id)
    for block in page.blocks:
        if not _shared(host, project, block.id):
            raise WriteupToolError(WriteupToolRefusal.PAGE_NOT_SHARED, "the whole page has to be shared for a check")
    found = writeup.handle(folder, binding.owner, "check", {"page_id": page_id})
    # A finding outside the page's own blocks and title can quote a page this agent was not given.
    return {**found, "findings": [
        item if item["block_id"] is not None or item["sentence"] in ("", page.title)
        else {**item, "sentence": "", "detail": _NOT_ON_PAGE if item["code"] == FindingCode.CONTRARY_NOT_ON_PAGE else ""}
        for item in found["findings"]
    ]}


def writeup_tools(host: ToolHost, permissions: frozenset[str]) -> tuple[NotebookTool, ...]:
    if "read" not in permissions:
        return ()

    def draft(question_id: str | None = None) -> dict[str, Any]:
        return host.run(lambda project: _asked(lambda: _draft(host, project, question_id)))

    def check(page_id: str) -> dict[str, Any]:
        return host.run(lambda project: _asked(lambda: _check(host, project, page_id)))

    calls = {WriteupToolName.DRAFT: draft, WriteupToolName.CHECK: check}
    for tool in WRITEUP_TOOLS:
        calls[tool.name].__doc__ = tool.description
    return tuple(NotebookTool(str(tool.name), calls[tool.name], True) for tool in WRITEUP_TOOLS)
