"""What a promoted block keeps: author, citations and, for a proof or a pinned figure, the identity of its source.

The identity is read from the check receipt or the evidence record when the change is proposed. The request names the
record and cannot describe it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from . import notebook_theory as theory
from .notebook_evidence import EvidenceStore
from .notebook_experiment_outputs import FIGURE_METHOD, KEPT_METHOD_PREFIX
from .notebook_project import NotebookProject

__all__ = ("FigureOrigin", "OriginKind", "PromotionError", "ProofOrigin", "promotion_metadata")


class OriginKind(StrEnum):
    PROOF = "proof"
    FIGURE = "figure"


class PromotionError(ValueError):
    """The named record is not one of this project, or not something a block can stand on."""


@dataclass(frozen=True, slots=True)
class ProofOrigin:
    receipt_id: str
    file: str
    declaration: str
    source_digest: str
    # The result of the check, and whether its sources were still the project's when the block was made.
    check: str
    source_state: str
    kind: OriginKind = OriginKind.PROOF


@dataclass(frozen=True, slots=True)
class FigureOrigin:
    evidence_revision: str
    figure_path: str
    figure_digest: str
    run_id: str
    # Path and digest of each file the run read.
    data: tuple[tuple[str, str], ...]
    kind: OriginKind = OriginKind.FIGURE


def _proof(project: NotebookProject, owner: Path, receipt_id: str) -> ProofOrigin:
    receipt = theory.handle(project, owner, "get", {"receipt_id": receipt_id})
    if receipt["status"] != "checked":
        raise PromotionError("the proof was not checked")
    target = receipt["preview"]["target"]
    return ProofOrigin(receipt_id, target["file"], target["name"], target["source_digest"], receipt["status"],
                       receipt["source_state"])


def _figure(project: NotebookProject, revision: str) -> FigureOrigin:
    pin = next((item for item in EvidenceStore(project).pins() if item.revision == revision), None)
    if pin is None or pin.withdrawn or not (pin.method == FIGURE_METHOD or pin.method.startswith(KEPT_METHOD_PREFIX)):
        raise PromotionError("no pinned figure or file of a run")
    return FigureOrigin(pin.revision, pin.source_path, pin.source_digest, pin.run_id, pin.inputs)


def promotion_metadata(
    project: NotebookProject, owner: Path, *, author: str, source: str, citations: list[str], by_agent: bool
) -> str:
    """Metadata of the new block. A passage is identified whole by its source string and has no further origin."""
    record: dict[str, object] = {"author": author, "source": source, "citations": citations}
    kind, _, identity = source.partition(":")
    if kind in tuple(OriginKind):
        if by_agent:
            # An agent's grant names the page it may write to, and no check receipt or evidence record.
            raise PromotionError("only the owner promotes a proof or a figure")
        found = _proof(project, owner, identity) if kind == OriginKind.PROOF else _figure(project, identity)
        record["origin"] = asdict(found)
    return json.dumps({"promotion": record}, sort_keys=True, separators=(",", ":"))
