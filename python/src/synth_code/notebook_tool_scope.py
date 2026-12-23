"""What one notebook turn may read, and which tools it is offered for that."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import notebook_context_assembly as context_assembly
from .limits import LIMITS
from .notebook_context_assembly import ContextItemKind
from .notebook_policy import PolicyError, Refusal, _read_input
from .notebook_project import NotebookProject, ProjectSnapshot
from .notebook_workspace import CodeFolder

__all__ = ("ReadScope", "ToolOffer", "TurnTool", "read_scope")

# An access grant names at most 256 targets.
_TARGETS_MAX = LIMITS.notebook_tool_scope_targets_max


class TurnTool(StrEnum):
    """The notebook tools a turn can use.

    ``notebook_scratch_append`` is absent on purpose. A scratch turn appends its answer once,
    through the reviewed path, and no tool writes on its own.
    """

    SEARCH = "notebook_search"
    READ = "notebook_read_revision"
    BACKLINKS = "notebook_backlinks"
    SCRATCH_READ = "notebook_scratch_read"
    PROPOSE = "notebook_propose_edit"
    INSPECT = "notebook_evidence_inspect"


class ToolOffer(StrEnum):
    """Why a turn has tools, or the exact reason it has none."""

    OFFERED = "offered"
    PROVIDER_UNSUPPORTED = "provider_unsupported"
    SCOPED_LOOKUP = "scoped_lookup"
    NOTHING_ATTACHED = "nothing_attached"


@dataclass(frozen=True, slots=True)
class ReadScope:
    """The exact targets the researcher approves with a turn."""

    blocks: tuple[str, ...]
    files: tuple[str, ...]
    scratchpads: tuple[str, ...]
    # More blocks were in reach than one grant can name. The nearest were kept.
    limited: bool

    def __post_init__(self) -> None:
        if not 1 <= len(self.targets) <= _TARGETS_MAX:
            raise ValueError("a read scope names 1 to 256 targets")

    @property
    def targets(self) -> tuple[str, ...]:
        return (*self.blocks, *self.files, *self.scratchpads)

    def tools(self, *, may_propose: bool) -> tuple[TurnTool, ...]:
        """Offer a tool only when some approved target can answer it."""
        offered = {
            TurnTool.SEARCH: bool(self.blocks),
            TurnTool.READ: bool(self.blocks or self.files),
            TurnTool.BACKLINKS: bool(self.blocks),
            TurnTool.SCRATCH_READ: bool(self.scratchpads),
            TurnTool.PROPOSE: may_propose,
            TurnTool.INSPECT: bool(self.files),
        }
        return tuple(tool for tool, usable in offered.items() if usable)

    def wire(self) -> dict[str, object]:
        return {
            "blocks": list(self.blocks),
            "files": list(self.files),
            "scratchpads": list(self.scratchpads),
            "limited": self.limited,
        }

    @classmethod
    def from_wire(cls, value: Mapping[str, object]) -> ReadScope:
        if set(value) != {"blocks", "files", "scratchpads", "limited"}:
            raise ValueError("invalid read scope fields")
        limited = value["limited"]
        if not isinstance(limited, bool):
            raise TypeError("invalid read scope limit")
        return cls(
            blocks=_names(value["blocks"]),
            files=_names(value["files"]),
            scratchpads=_names(value["scratchpads"]),
            limited=limited,
        )

    def message(self, selection: Mapping[str, object] | None) -> str:
        """The names a model needs to ask for something. File names are project data, so this is data."""
        listing: dict[str, object] = {
            "readable_blocks": len(self.blocks),
            "readable_files": list(self.files),
            "readable_scratchpads": list(self.scratchpads),
        }
        if selection is not None:
            listing["selected"] = {"kind": selection["kind"], "target": selection["target_id"]}
        return "Notebook scope (data): " + json.dumps(listing, sort_keys=True, ensure_ascii=False)


def _names(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) and name for name in value):
        raise ValueError("invalid read scope targets")
    return tuple(value)


def _readable_files(root: Path, paths: Sequence[str]) -> tuple[str, ...]:
    """Keep the attached files that exist. A deleted attachment is not a reason to refuse a turn."""
    readable = []
    for path in dict.fromkeys(paths):
        if any(part.startswith(".") for part in path.split("/")):
            continue
        try:
            _read_input(root, path)
        except PolicyError as refusal:
            if refusal.code in (Refusal.INPUT_UNAVAILABLE, Refusal.INPUT_LIMIT):
                continue
            raise
        readable.append(path)
    return tuple(readable)


def read_scope(
    project: NotebookProject | CodeFolder,
    owner: Path,
    snapshot: ProjectSnapshot,
    *,
    selection: Mapping[str, object] | None,
    context_selection: Mapping[str, object] | None,
) -> ReadScope | None:
    """Resolve what the composer's Context list offers for this attachment, or None for nothing.

    That is the attached item, its subtree, its page, its links and backlinks, and the files
    attached to it. An attached item the researcher removed from the list is not readable either.
    """
    choices = {k: v for k, v in (context_selection or {}).items() if k != "assembly_digest"}
    report = context_assembly.preview_context_assembly(
        project, owner, {**choices, "context": selection}
    )
    if report["revision"] != snapshot.revision:
        raise context_assembly.ContextAssemblyError("stale_context_assembly", "project changed")
    pages = {page.id: [block.id for block in page.blocks] for page in snapshot.pages}
    blocks = {block.id: block for page in snapshot.pages for block in page.blocks}
    near: list[str] = []
    far: list[str] = []
    files: list[str] = []
    scratchpads: list[str] = []
    removed: set[str] = set()
    for item in report["items"]:
        locator, target = item["locator"], item["target_id"]
        match ContextItemKind(item["kind"]):
            case ContextItemKind.SELECTED_SUBTREE:
                near.extend(locator["block_ids"])
            case ContextItemKind.CURRENT_PAGE:
                far.extend(pages[locator["page_id"]])
            case ContextItemKind.LINKED_REFERENCES if locator["block_id"] is not None:
                near.append(target)
            case ContextItemKind.LINKED_REFERENCES:
                far.extend(pages[target])
            case ContextItemKind.PRIOR_TURNS | ContextItemKind.THREAD_SELECTION:
                pass
            case _ if not item["included"]:
                removed.add(target)
            case ContextItemKind.CURRENT_BLOCK:
                near.append(target)
                files.extend(ref for ref in blocks[target].references if ref not in blocks)
            case ContextItemKind.SOURCE_SELECTION | ContextItemKind.LEAN_DECLARATION:
                files.append(target)
            case ContextItemKind.EXPERIMENT_SELECTION:
                if locator["kind"] == "trial":
                    files.append(target)
            case ContextItemKind.SCRATCH_SELECTION:
                scratchpads.append(target)
    readable = _readable_files(project.root, [path for path in files if path not in removed])
    reach = [target for target in dict.fromkeys((*near, *far)) if target not in removed]
    room = _TARGETS_MAX - len(readable) - len(scratchpads)
    if not (reach or readable or scratchpads):
        return None
    return ReadScope(
        blocks=tuple(reach[:room]),
        files=readable,
        scratchpads=tuple(scratchpads),
        limited=len(reach) > room,
    )
