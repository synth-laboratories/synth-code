"""The one edit a turn may put into the researcher's review queue."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeAlias

from . import notebook_mcp as mcp
from .notebook_grant_binding import NotebookGrantBinding, NotebookMCPError
from .notebook_lean_edit import LeanEditError, check_declaration_edit
from .notebook_project import NotebookProject
from .notebook_review import ReviewStore
from .notebook_tool_shape import JsonValue
from .notebook_workspace import CodeFolder

__all__ = ("ApprovedExcerpt", "EditProposer", "Project", "ToolRefusal", "TurnToolRefused")

Project: TypeAlias = NotebookProject | CodeFolder


class ToolRefusal(StrEnum):
    """Refusals that belong to the turn. A grant's own refusals keep their notebook_mcp code."""

    NOT_OFFERED = "notebook_tool_not_offered"
    ARGUMENTS_INVALID = "notebook_tool_arguments_invalid"
    PROJECT_CHANGED = "notebook_tool_project_changed"
    FILE_CHANGED = "notebook_tool_file_changed"
    SELECTION_CHANGED = "notebook_tool_selection_changed"
    READ_LIMIT = "notebook_tool_read_limit"
    ALREADY_PROPOSED = "notebook_tool_already_proposed"
    OUTSIDE_TARGET = "notebook_tool_edit_outside_target"
    OUTSIDE_EXCERPT = "notebook_tool_edit_outside_excerpt"
    OUTSIDE_DECLARATION = "notebook_tool_edit_outside_declaration"
    TARGET_TOO_LARGE = "notebook_tool_target_too_large"


class TurnToolRefused(ValueError):
    def __init__(self, code: ToolRefusal, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class ApprovedExcerpt:
    """The only text an edit turn may change. ``declaration`` names the Lean declaration it is, if it is one."""

    kind: str
    target: str
    start: int
    end: int
    text: str
    declaration: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("block", "file") or not 0 <= self.start < self.end:
            raise ValueError("invalid approved excerpt")


@dataclass(slots=True)
class EditProposer:
    """Holds the edit grant, which names the selected target and nothing else."""

    project: Project
    grant: NotebookGrantBinding
    excerpt: ApprovedExcerpt
    revision: str
    author: str
    turn_id: str
    proposal_id: str | None = None

    def tool(self) -> mcp.NotebookTool:
        tools = mcp.bound_notebook_tools(self.grant, project=self.project)
        return next(tool for tool in tools if tool.name == "notebook_propose_edit")

    def propose(self, arguments: Mapping[str, JsonValue]) -> dict[str, object]:
        if self.proposal_id is not None:
            raise TurnToolRefused(ToolRefusal.ALREADY_PROPOSED, "this turn already proposed an edit")
        after = self._single_edit(arguments)
        original = mcp.notebook_read_revision(
            self.project, self.grant.grant_id, self.grant.agent_id, self.excerpt.target, owner=self.grant.owner
        )
        if original["truncated"]:
            raise TurnToolRefused(ToolRefusal.TARGET_TOO_LARGE, "target is too large to edit whole")
        self._check_outside(original["text"], after)
        edit = {
            "kind": self.excerpt.kind, "target": self.excerpt.target, "after": after,
            "expected_digest": original["digest"],
        }
        group = {"id": "suggestion", "citations": ["turn:" + self.turn_id], "edits": [edit]}
        try:
            stored = self.tool().call(groups=[group], base_revision=self.revision, author=self.author)
        except NotebookMCPError:
            # The tool can store a proposal and then refuse, when the project moves in between.
            # The grant is this turn's alone, so the store says which happened.
            self.proposal_id = self._stored()
            if self.proposal_id is None:
                raise
        else:
            self.proposal_id = stored["proposal_id"]
        return {"proposal_id": self.proposal_id, "target": self.excerpt.target, "review_required": True}

    def _single_edit(self, arguments: Mapping[str, JsonValue]) -> str:
        groups = arguments["groups"]
        edits = [edit for group in groups for edit in group["edits"]]
        approved = (self.excerpt.kind, self.excerpt.target)
        if len(edits) != 1 or (edits[0]["kind"], edits[0]["target"]) != approved:
            raise TurnToolRefused(
                ToolRefusal.OUTSIDE_TARGET, "only the selected target may change, in one edit"
            )
        return edits[0]["after"]

    def _check_outside(self, text: str, after: str) -> None:
        start, end = self.excerpt.start, self.excerpt.end
        if text[start:end] != self.excerpt.text:
            raise TurnToolRefused(ToolRefusal.SELECTION_CHANGED, "selected text changed since approval")
        before, behind = text[:start], text[end:]
        kept = after.startswith(before) and after.endswith(behind)
        if not kept or len(after) < len(before) + len(behind):
            raise TurnToolRefused(
                ToolRefusal.OUTSIDE_EXCERPT, "text outside the selected excerpt must stay the same"
            )
        if self.excerpt.declaration is not None:
            try:
                check_declaration_edit(text, after, self.excerpt.declaration)
            except LeanEditError as exc:
                raise TurnToolRefused(ToolRefusal.OUTSIDE_DECLARATION, exc.detail) from exc

    def _stored(self) -> str | None:
        rows = ReviewStore(self.project, self.grant.owner).list()
        return next((row["id"] for row in rows if row["grant_id"] == self.grant.grant_id), None)
