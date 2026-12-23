"""What a research run inherited, as four different kinds with pinned digests.

- A fresh retry repeats the question and inherits no output.
- A resume continues from a checkpoint its parent wrote.
- A follow-up adds written directions to a named earlier artifact.
- Downstream work transforms or reviews one or more earlier artifacts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "LINEAGE_SCHEMA",
    "Downstream",
    "FollowUp",
    "FreshRetry",
    "Inherited",
    "Lineage",
    "LineageCode",
    "LineageError",
    "Resume",
    "Root",
    "RunKind",
    "check_lineage",
    "lineage_receipt",
    "read_lineage_receipt",
]

LINEAGE_SCHEMA = "econ-trace.lineage/1"
_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_RECEIPT_KEYS = frozenset({"schema", "kind", "question", "parents", "directions"})


class RunKind(StrEnum):
    ROOT = "root"
    RETRY = "retry"
    RESUME = "resume"
    FOLLOW_UP = "follow-up"
    DOWNSTREAM = "downstream"


class LineageCode(StrEnum):
    DIGEST_INVALID = "lineage_digest_invalid"
    PARENT_MISSING = "lineage_parent_missing"
    RETRY_INHERITS_OUTPUT = "retry_inherits_output"
    RECEIPT_INVALID = "lineage_receipt_invalid"
    RECEIPT_DIFFERS = "lineage_receipt_differs"
    DIRECTIONS_MISSING = "follow_up_directions_missing"


class LineageError(ValueError):
    def __init__(self, code: LineageCode, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _digest(value: str, name: str) -> None:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise LineageError(LineageCode.DIGEST_INVALID, f"{name} must be a SHA-256 digest")


@dataclass(frozen=True, slots=True)
class Inherited:
    """An earlier run and the output taken from it. ``manifest`` is set when it is in another bundle."""

    run: str
    artifact: str | None
    manifest: str | None = None

    def __post_init__(self) -> None:
        if not self.run:
            raise LineageError(LineageCode.PARENT_MISSING, "the parent run needs an id")
        if self.artifact is not None:
            _digest(self.artifact, "artifact")
        if self.manifest is not None:
            _digest(self.manifest, "manifest")

    def to_dict(self) -> dict[str, str | None]:
        return {"manifest": self.manifest, "run": self.run, "artifact": self.artifact}


@dataclass(frozen=True, slots=True)
class Root:
    @property
    def kind(self) -> RunKind:
        return RunKind.ROOT

    @property
    def parents(self) -> tuple[Inherited, ...]:
        return ()

    @property
    def directions(self) -> str | None:
        return None


@dataclass(frozen=True, slots=True)
class FreshRetry:
    parent_run: str
    parent_manifest: str | None = None

    @property
    def kind(self) -> RunKind:
        return RunKind.RETRY

    @property
    def parents(self) -> tuple[Inherited, ...]:
        return (Inherited(self.parent_run, None, self.parent_manifest),)

    @property
    def directions(self) -> str | None:
        return None


@dataclass(frozen=True, slots=True)
class Resume:
    checkpoint: Inherited

    def __post_init__(self) -> None:
        _digest(self.checkpoint.artifact or "", "checkpoint")

    @property
    def kind(self) -> RunKind:
        return RunKind.RESUME

    @property
    def parents(self) -> tuple[Inherited, ...]:
        return (self.checkpoint,)

    @property
    def directions(self) -> str | None:
        return None


@dataclass(frozen=True, slots=True)
class FollowUp:
    artifact: Inherited
    directions: str

    def __post_init__(self) -> None:
        _digest(self.artifact.artifact or "", "artifact")
        _digest(self.directions, "directions")

    @property
    def kind(self) -> RunKind:
        return RunKind.FOLLOW_UP

    @property
    def parents(self) -> tuple[Inherited, ...]:
        return (self.artifact,)


@dataclass(frozen=True, slots=True)
class Downstream:
    inputs: tuple[Inherited, ...]

    def __post_init__(self) -> None:
        if not self.inputs:
            raise LineageError(LineageCode.PARENT_MISSING, "downstream work needs an input")
        for item in self.inputs:
            _digest(item.artifact or "", "input")

    @property
    def kind(self) -> RunKind:
        return RunKind.DOWNSTREAM

    @property
    def parents(self) -> tuple[Inherited, ...]:
        return self.inputs

    @property
    def directions(self) -> str | None:
        return None


Lineage = Root | FreshRetry | Resume | FollowUp | Downstream


def lineage_receipt(lineage: Lineage, *, question: str) -> dict[str, object]:
    """The evidence object of a run that has parents."""
    _digest(question, "question")
    return {
        "schema": LINEAGE_SCHEMA,
        "kind": lineage.kind.value,
        "question": question,
        "parents": [parent.to_dict() for parent in lineage.parents],
        "directions": lineage.directions,
    }


def read_lineage_receipt(raw: bytes) -> dict[str, object] | None:
    """Decode a lineage receipt, or return ``None`` for any other evidence object."""
    if not raw.startswith(b'{"directions"') or LINEAGE_SCHEMA.encode() not in raw:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise LineageError(LineageCode.RECEIPT_INVALID, "the receipt is not JSON") from exc
    if type(value) is not dict or value.keys() != _RECEIPT_KEYS:
        raise LineageError(LineageCode.RECEIPT_INVALID, "the receipt has other fields")
    return value


def check_lineage(
    run: Mapping[str, object], *, question: str, evidence: Sequence[bytes]
) -> str | None:
    """Check one run's parents against its receipt. Return the directions digest, if it has one."""
    kind = RunKind(run["kind"])
    parents = run["parents"]
    if kind is RunKind.RETRY and any(parent["artifact"] is not None for parent in parents):
        raise LineageError(
            LineageCode.RETRY_INHERITS_OUTPUT,
            f"run {run['id']!r} is a fresh retry and names an inherited output",
        )
    receipts = [receipt for raw in evidence if (receipt := read_lineage_receipt(raw)) is not None]
    if not receipts:
        return None
    expected = {
        "schema": LINEAGE_SCHEMA,
        "kind": kind.value,
        "question": question,
        "parents": parents,
        "directions": receipts[0]["directions"],
    }
    if len(receipts) > 1 or receipts[0] != expected:
        raise LineageError(
            LineageCode.RECEIPT_DIFFERS, f"run {run['id']!r} differs from its lineage receipt"
        )
    directions = receipts[0]["directions"]
    if (directions is not None) != (kind is RunKind.FOLLOW_UP):
        raise LineageError(
            LineageCode.DIRECTIONS_MISSING, f"run {run['id']!r} is {kind.value}: check its directions"
        )
    if directions is not None:
        _digest(directions, "directions")
    return directions
