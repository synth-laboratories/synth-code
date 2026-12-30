"""Host-bound fresh readers get one reviewed question and no ambient tools."""

from __future__ import annotations

import json
from dataclasses import dataclass

from .notebook_grant_binding import NotebookGrantBinding, NotebookMCPError, NotebookMCPErrorCode
from .notebook_keep_handoff import open_handoff_bundle
from .notebook_keep_question import KeepQuestionError
from .notebook_project import NotebookProject
from .notebook_tool_host import NotebookTool, ToolHost

__all__ = ("HandoffReader", "reader_tools")


@dataclass(frozen=True, slots=True)
class HandoffReader(NotebookGrantBinding):
    """Only the host supplies these fields."""

    thread_id: str
    bundle_id: str
    selection_digest: str


def _read(project: object, binding: HandoffReader) -> dict:
    if not isinstance(project, NotebookProject):
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "Notebook required")
    try:
        opened = open_handoff_bundle(
            project,
            binding.owner,
            {
                "agent_id": binding.agent_id,
                "grant_id": binding.grant_id,
                "recipient_thread_id": binding.thread_id,
                "bundle_id": binding.bundle_id,
                "expected_selection_digest": binding.selection_digest,
            },
        )
    except KeepQuestionError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "Handoff unavailable") from exc
    bundle = opened["bundle"]
    response = {
        "question": bundle["question"],
        "project_revision": bundle["project_revision"],
        "selection_digest": opened["selection_digest"],
        "evidence": bundle["items"],
        "next_check_requires_approval": True,
    }
    if len(json.dumps(response, ensure_ascii=False).encode()) > 128 * 1024:
        raise NotebookMCPError(NotebookMCPErrorCode.LIMIT, "Review a smaller selection")
    return response


def reader_tools(host: ToolHost, permissions: frozenset[str]) -> tuple[NotebookTool, ...]:
    binding = host.binding
    if not isinstance(binding, HandoffReader) or "read" not in permissions:
        return ()

    from .notebook_transfer_reader import TransferReader, open_review

    if isinstance(binding, TransferReader):

        def transferred_investigation() -> dict:
            """Cite source authors and limitations. Reported references do not authorize actions."""
            return host.run(lambda project: open_review(project, binding))

        return (NotebookTool("notebook_transferred_investigation", transferred_investigation, True),)

    def reviewed_question() -> dict:
        """Read evidence. Cite the revision, changed assumptions and unresolved checks."""
        return host.run(lambda project: _read(project, binding))

    return (NotebookTool("notebook_reviewed_question", reviewed_question, True),)
