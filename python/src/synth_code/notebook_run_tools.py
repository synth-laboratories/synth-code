"""The notebook tools a connected coding run is offered, and how one call is answered (SUB-1144).

The list is fixed, so a run sees the same tools whether or not it is connected. What a call may
touch is decided on every call, from the owner's store.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TypeAlias, get_args

from . import notebook_access as access
from . import notebook_connection as connections
from . import notebook_mcp as mcp
from .limits import LIMITS
from .notebook_access import AccessError
from .notebook_authorship import without_authors
from .notebook_connection import Connection, ConnectionRefused, Project
from .notebook_grant_binding import NotebookGrantBinding, NotebookMCPError
from .notebook_lean_trial import LeanTrialRefused
from .notebook_lean_trial_agent import LEAN_TRIAL_TOOLS, LeanTrialToolName, lean_trial
from .notebook_limited import cut_text
from .notebook_project import Block, NotebookProject, Page, ProjectError
from .notebook_review import ReviewError, ReviewStore
from .notebook_run_locator import RunLocator
from .notebook_threads import ThreadError
from .notebook_tool_host import NotebookTool
from .notebook_tool_journal import ToolCallRecord, ToolOutcome
from .notebook_tool_shape import arguments_shape
from .notebook_views_agent import VIEW_TOOLS
from .notebook_views_document import holds_view
from .notebook_views_schema import ViewError
from .notebook_widgets_agent import WIDGET_TOOLS
from .notebook_widgets_schema import WidgetError, holds_widget
from .notebook_workspace import source_project
from .notebook_writeup_agent import WRITEUP_TOOLS, WriteupToolError

__all__ = ("RUN_TOOLS", "RunTool", "ToolDefinition", "ToolReply", "answer", "refused")

PENDING_MAX = LIMITS.notebook_run_tools_pending_max
_HIT_CHARS = LIMITS.notebook_run_tools_hit_chars
_ASKED_CHARS = LIMITS.notebook_run_tools_asked_chars


class RunTool(StrEnum):
    SCOPE = "notebook_scope"
    SEARCH = "notebook_search"
    READ = "notebook_read_revision"
    BACKLINKS = "notebook_backlinks"
    PROPOSE = "notebook_propose_edit"
    VIEW_READ = "notebook_view_read"
    VIEW_PREVIEW = "notebook_view_preview"
    VIEW_PROPOSE = "notebook_view_propose"
    VIEW_STATE = "notebook_view_state"
    VIEW_POINT = "notebook_view_point"
    VIEW_REQUEST_ACTION = "notebook_view_request_action"
    WIDGET_READ = "notebook_widget_read"
    WIDGET_PROPOSE = "notebook_widget_propose"
    WRITEUP_DRAFT = "notebook_writeup_draft"
    WRITEUP_CHECK = "notebook_writeup_check"
    LEAN_TRY = "notebook_lean_try"
    LEAN_CLOSE = "notebook_lean_close"


class RunToolRefusal(StrEnum):
    NOT_SHARED = "notebook_tool_not_shared"
    VIEW_BLOCK = "notebook_tool_block_is_a_view"
    WIDGET_BLOCK = "notebook_tool_block_is_a_widget"
    REVIEW_FULL = "notebook_tool_review_full"


class RunToolRefused(ValueError):
    def __init__(self, code: RunToolRefusal, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


# Every refusal the notebook modules raise. Anything else is a defect, and says so.
RefusalError: TypeAlias = (
    RunToolRefused | ConnectionRefused | NotebookMCPError | ViewError | WidgetError | ReviewError | AccessError | ProjectError
    | ThreadError | WriteupToolError | LeanTrialRefused
)
_REFUSALS = get_args(RefusalError)


class SinceApproval(StrEnum):
    """How a shared block compares with the text the owner approved."""

    UNCHANGED = "unchanged"
    CHANGED = "changed"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: RunTool
    description: str
    input_schema: Mapping[str, object]
    read_only: bool


@dataclass(frozen=True, slots=True)
class ToolReply:
    text: str
    refused: bool


def _propose(target: str, after: str, expected_digest: str) -> None:
    """The shape of a run's one-block proposal. ``_Session`` turns it into a review edit."""


def _scope() -> None:
    """``notebook_scope`` takes no arguments."""


_GRANT = frozenset({"project", "grant_id", "agent_id", "owner"})
_NOTE_TOOLS: tuple[tuple[RunTool, Callable[..., object], frozenset[str], str], ...] = (
    (
        RunTool.SCOPE, _scope, frozenset(),
        ("List what the researcher shared with this run, what changed since, and which of your proposals still wait for "
        "review. file_digests are the digests a view or widget names. Call this first."),
    ),
    (
        RunTool.SEARCH, mcp.notebook_search, _GRANT | {"revision"},
        "Search the shared blocks for one exact phrase, ignoring case. Prefer a single distinctive word.",
    ),
    (
        RunTool.READ, mcp.notebook_read_revision, _GRANT | {"revision"},
        "Read a shared block by ID, or a shared file by path. The digest identifies this exact text.",
    ),
    (RunTool.BACKLINKS, mcp.notebook_backlinks, _GRANT, "List the shared blocks that link to a shared block."),
    (
        RunTool.PROPOSE, _propose, frozenset(),
        ("Propose a shared block's complete new text for the researcher to review. Nothing is written until they "
        "accept it. expected_digest is the digest your last read of the block returned."),
    ),
)
_READ_ONLY = frozenset({
    RunTool.SCOPE, RunTool.SEARCH, RunTool.READ, RunTool.BACKLINKS, RunTool.VIEW_READ, RunTool.VIEW_PREVIEW,
    RunTool.VIEW_STATE, RunTool.WIDGET_READ, RunTool.WRITEUP_DRAFT, RunTool.WRITEUP_CHECK,
})
RUN_TOOLS: tuple[ToolDefinition, ...] = (
    *(
        ToolDefinition(name, description, arguments_shape(shape, host_owned=owned).wire(), name in _READ_ONLY)
        for name, shape, owned, description in _NOTE_TOOLS
    ),
    *(
        ToolDefinition(RunTool(str(tool.name)), tool.description, tool.input_schema, RunTool(str(tool.name)) in _READ_ONLY)
        for tool in (*VIEW_TOOLS, *WIDGET_TOOLS, *WRITEUP_TOOLS, *LEAN_TRIAL_TOOLS)
    ),
)


class _Session:
    """One call's authority, read from the owner store just now."""

    def __init__(self, project: Project, owner: Path, connection: Connection) -> None:
        self.project, self.owner, self.connection = project, owner, connection
        self.binding = NotebookGrantBinding(project.root, owner, connection.grant_id, connection.identity.agent_id)

    def check(self) -> None:
        connections.active(self.project, self.owner, self.connection.identity, self.connection.id)

    def run(self, tool: RunTool, arguments: Mapping[str, object]) -> dict[str, object]:
        if tool is RunTool.SCOPE:
            return self._scope()
        if tool in (RunTool.LEAN_TRY, RunTool.LEAN_CLOSE):
            return self._lean_trial(LeanTrialToolName(str(tool)), arguments)
        offered = {
            bound.name: bound
            for bound in mcp.bound_notebook_tools(
                self.binding, require_active=self.check, project=self.project,
                workspace=Path(self.connection.identity.workspace),
            )
        }
        if tool not in offered:
            raise RunToolRefused(RunToolRefusal.NOT_SHARED, "the owner shared the notebook to read, not to propose")
        if tool is RunTool.PROPOSE:
            return self._propose(offered[tool], **arguments)
        data = offered[tool].call(**arguments)
        match tool:
            case RunTool.SEARCH | RunTool.BACKLINKS:
                compared = self._comparison()
                return {**data, "hits": [{**_shortened(hit), "since_approval": compared(hit["target"])} for hit in data["hits"]]}
            case RunTool.READ if data["target_kind"] == "block":
                return {**data, "since_approval": self._comparison()(data["target"])}
            case _:
                return data

    def _lean_trial(self, tool: LeanTrialToolName, arguments: Mapping[str, object]) -> dict[str, object]:
        mcp.verify_active_grant(self.project, self.owner, self.connection.grant_id, self.connection.identity.agent_id)
        return lean_trial(self.project, self.binding, tool, **arguments)

    def _approved(self) -> tuple[dict[str, Page], dict[str, Block]]:
        pages, blocks = _indexed(self.project.revision(self.connection.revision).pages)
        for block, revision in connections.added(self.project, self.owner, self.connection).items():
            _, then = _indexed(self.project.revision(revision).pages)
            blocks[block] = then[block]
        return pages, blocks

    def _comparison(self) -> Callable[[str], str]:
        _, before = self._approved()
        _, now = _indexed(self.project.read().pages)
        return lambda target: str(_since(before.get(target), now.get(target)))

    def _scope(self) -> dict[str, object]:
        grant = mcp.verify_active_grant(
            self.project, self.owner, self.connection.grant_id, self.connection.identity.agent_id
        )
        current = self.project.read()
        pages, blocks = _indexed(current.pages)
        approved_pages, approved_blocks = self._approved()
        paged = self.connection.share.kind in (connections.ShareKind.PAGE, connections.ShareKind.PAGES)
        return {
            "share": str(self.connection.share.kind),
            "access": str(self.connection.access),
            "seconds_left": max(0, int(grant["expires"] - time.time())),
            "project_revision": current.revision,
            "approved_revision": self.connection.revision,
            # A shared block says nothing about the page it is on.
            "pages": [
                {
                    "page": i, "title": pages[i].title if i in pages else None,
                    "since_approval": str(_since(approved_pages.get(i), pages.get(i))),
                }
                for i in self.connection.share.ids
            ] if paged else [],
            "blocks": [
                {"target": i, "since_approval": str(_since(approved_blocks.get(i), blocks.get(i))), **_held(blocks.get(i))}
                for i in grant["targets"] if i in approved_blocks
            ],
            "files": [i for i in grant["targets"] if i not in approved_blocks],
            # A view or widget names its file by digest, and a file too large to read has no other way to give one.
            "file_digests": {i: access.file_digest(self.project, i) for i in grant["targets"] if i not in approved_blocks},
            # A proposal changes no block, so without this list Core takes its own proposal for lost.
            "waiting_proposals": [
                {"proposal_id": group["proposal_id"], "targets": [edit["target"] for edit in group["edits"]]}
                for group in self._groups() if group["state"] == "pending"
            ],
        }

    def _propose(self, tool: NotebookTool, target: str, after: str, expected_digest: str) -> dict[str, object]:
        """Ask for the same change twice and there is still one proposal: Core may repeat a timed-out call."""
        _, blocks = _indexed(self.project.read().pages)
        if target in blocks and holds_view(blocks[target]):
            raise RunToolRefused(RunToolRefusal.VIEW_BLOCK, "change a view with notebook_view_propose")
        if target in blocks and holds_widget(blocks[target]):
            raise RunToolRefused(RunToolRefusal.WIDGET_BLOCK, "change a widget with notebook_widget_propose")
        earlier = self._earlier(target, after, expected_digest)
        if earlier is not None:
            return earlier
        if sum(group["state"] == "pending" for group in self._groups()) >= PENDING_MAX:
            raise RunToolRefused(RunToolRefusal.REVIEW_FULL, f"{PENDING_MAX} proposals are waiting for the owner")
        edit = {"kind": "block", "target": target, "after": after, "expected_digest": expected_digest}
        try:
            tool.call(
                groups=[{"id": "suggestion", "edits": [edit]}], base_revision=self.project.read().revision,
                author=self.connection.identity.label,
            )
        except NotebookMCPError:
            # It can be stored and then refused, when the notebook changes in between.
            stored = self._earlier(target, after, expected_digest)
            if stored is None:
                raise
            return stored
        stored = self._earlier(target, after, expected_digest)
        assert stored is not None
        return stored

    def _groups(self) -> list[dict[str, object]]:
        rows = ReviewStore(self.project, self.owner).list()
        return [
            {**group, "proposal_id": row["id"]}
            for row in rows if row["grant_id"] == self.connection.grant_id for group in row["groups"]
        ]

    def _earlier(self, target: str, after: str, expected_digest: str) -> dict[str, object] | None:
        for group in self._groups():
            edit = group["edits"][0]
            if (edit["kind"], edit["target"]) != ("block", target):
                continue
            if edit["after"]["block"]["text"] == after and _sha256(edit["before"]["block"]["text"]) == expected_digest:
                return {
                    "proposal_id": group["proposal_id"], "target": target, "state": group["state"],
                    "review_required": True,
                }
        return None


def _indexed(pages: tuple[Page, ...]) -> tuple[dict[str, Page], dict[str, Block]]:
    return {page.id: page for page in pages}, {block.id: block for page in pages for block in page.blocks}


def _held(block: Block | None) -> dict[str, str]:
    """What stands in a block besides text. Its text alone reads like any other."""
    if block is None:
        return {}
    return {"holds": "view"} if holds_view(block) else {"holds": "widget"} if holds_widget(block) else {}


def _since(before: Page | Block | None, now: Page | Block | None) -> SinceApproval:
    if now is None:
        return SinceApproval.DELETED
    return SinceApproval.UNCHANGED if _shared(before) == _shared(now) else SinceApproval.CHANGED


def _shared(item: Page | Block | None) -> Page | Block | None:
    """What an agent was given of it. Who wrote which word is not, so a change of that alone is no change."""
    if isinstance(item, Page):
        return replace(item, blocks=tuple(map(without_authors, item.blocks)))
    return item if item is None else without_authors(item)


def _shortened(hit: Mapping[str, object]) -> dict[str, object]:
    """A digest covers a whole text, so a shortened one has none."""
    text = str(hit["text"])
    if len(text) <= _HIT_CHARS:
        return dict(hit)
    return {**hit, "text": text[:_HIT_CHARS], "truncated": True, "digest": None}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def answer(locator: RunLocator, name: str, arguments: Mapping[str, object]) -> ToolReply:
    """Answer one call. The journal is written first, so nothing leaves that the owner cannot see."""
    try:
        tool = RunTool(name)
        owner = Path(locator.owner)
        project = source_project(NotebookProject.open(Path(locator.notes_root)), owner)
        connection = connections.held(project, owner, locator.identity, locator.connection_id)
    except _REFUSALS as error:
        return refused(error)
    session = _Session(project, owner, connection)
    failure: RefusalError | None = None
    try:
        session.check()
        data = session.run(tool, arguments)
        session.check()
        reply = ToolReply(_json({"status": "ok", "data": {k: v for k, v in data.items() if k != "grant_id"}}), False)
    except _REFUSALS as error:
        data, failure, reply = {}, error, refused(error)
    try:
        connections.record_call(project, owner, connection, _record(project, tool, arguments, data, reply, failure))
    except _REFUSALS as error:
        return refused(error)
    return reply


def refused(error: RefusalError) -> ToolReply:
    return ToolReply(_json({"status": "refused", "code": str(error.code), "detail": _detail(error)}), True)


def _detail(error: RefusalError) -> str:
    return str(error).removeprefix(f"{error.code}: ")


def _record(
    project: Project, tool: RunTool, arguments: Mapping[str, object], data: Mapping[str, object], reply: ToolReply,
    failure: RefusalError | None,
) -> ToolCallRecord:
    encoded = reply.text.encode()
    query = arguments.get("query")
    asked = tuple(
        cut_text(value, _ASKED_CHARS) for key in ("target", "view_id", "widget_id", "page_id") if isinstance(value := arguments.get(key), str)
    )
    hits = data.get("hits")
    proposal_id = data.get("proposal_id")
    return ToolCallRecord(
        tool=str(tool), outcome=_outcome(tool, failure), revision=project.read().revision, result_bytes=len(encoded),
        result_sha256=hashlib.sha256(encoded).hexdigest(),
        query=cut_text(query, _ASKED_CHARS) if isinstance(query, str) else None,
        # A search or backlink call discloses its hits, so those are what the run read.
        targets=tuple(hit["target"] for hit in hits) if isinstance(hits, list) else asked,
        code=None if failure is None else str(failure.code),
        detail=None if failure is None else cut_text(_detail(failure), _ASKED_CHARS),
        proposal_id=proposal_id if isinstance(proposal_id, str) else None,
    )


def _outcome(tool: RunTool, failure: RefusalError | None) -> ToolOutcome:
    if failure is not None:
        return ToolOutcome.REFUSED
    match tool:
        case RunTool.PROPOSE | RunTool.VIEW_PROPOSE | RunTool.WIDGET_PROPOSE:
            return ToolOutcome.PROPOSED
        case RunTool.VIEW_POINT:
            return ToolOutcome.MARKED
        case RunTool.VIEW_REQUEST_ACTION:
            return ToolOutcome.REQUESTED
        case RunTool.LEAN_TRY | RunTool.LEAN_CLOSE:
            return ToolOutcome.TRIED
        case _:
            return ToolOutcome.READ


def _json(value: Mapping[str, object]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
