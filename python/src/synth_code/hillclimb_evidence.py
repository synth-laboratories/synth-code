"""Bind an attached Hillclimb run's evidence for the side agents' ``hillclimb_evidence`` tool (SYN-6492).

When Synth Code attaches to or follows a Hillclimb run (``source-feed`` of
``hillclimb-experiments`` or ``hillclimb-ar``), :func:`bind_attached_run` sends the daemon op
``hillclimb.evidence.bind {hillclimb_run, directory}``. The op upserts the run's evidence scope,
so attaching to a different run rebinds (the old run's refs are then out of scope) and a
reattach to the same run changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .glyph_registration import local_glyph_path

__all__ = [
    "OP",
    "EvidenceBinding",
    "EvidenceScope",
    "bind_attached_run",
    "bind_evidence",
    "evidence_scope",
]

OP = "hillclimb.evidence.bind"
_PLUGIN = "hillclimb"


class EvidenceBinding(StrEnum):
    """What a bind did to the run's earlier binding (the op's receipt ``binding``)."""

    NEW = "new"
    UNCHANGED = "unchanged"
    REPLACED = "replaced"


@dataclass(frozen=True)
class EvidenceScope:
    hillclimb_run: str
    directory: Path


def evidence_scope(source_spec: str | None, endpoint: str | None) -> EvidenceScope | None:
    """The Hillclimb run and evidence directory an attach follows; ``None`` when it follows none.

    The experiments source reads a receipts document, so its directory is the document's
    folder; the AR source reads a run directory.
    """
    from synth_code_plugins.hillclimb import run_sources

    if source_spec not in run_sources.SOURCES:
        return None
    local = local_glyph_path(endpoint)
    if local is None:
        return None
    path = local.resolve(strict=True)
    run = run_sources.project(source_spec, path)["run"]
    directory = path.parent if path.is_file() else path
    return EvidenceScope(hillclimb_run=run, directory=directory)


def bind_evidence(client, scope: EvidenceScope) -> EvidenceBinding:
    """Bind ``scope`` as ``client.run``'s Hillclimb evidence; refusals are raised unchanged."""
    receipt = client.send(OP, hillclimb_run=scope.hillclimb_run, directory=str(scope.directory))
    return EvidenceBinding(receipt["binding"])


def bind_attached_run(
    client, plugin: str, source_spec: str | None, endpoint: str | None
) -> EvidenceBinding | None:
    """Bind the run a ``source-feed`` attach follows; ``None`` when the attach is no Hillclimb run."""
    if plugin != _PLUGIN:
        return None
    scope = evidence_scope(source_spec, endpoint)
    return None if scope is None else bind_evidence(client, scope)
