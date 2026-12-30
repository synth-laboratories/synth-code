"""Opaque references for research apps. Only the provider may resolve the value."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import asdict, dataclass

__all__ = ("Location", "Ref", "Trail", "seal")


def seal(value: object) -> str:
    data = json.dumps(
        value, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()
    return hashlib.sha256(data).hexdigest()


_NAME = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
_PREFIX = "synth-ref:v1:"


@dataclass(frozen=True, slots=True)
class Ref:
    workspace: str
    project: str
    provider: str
    kind: str
    object_id: str
    revision: str | None = None
    subtarget: str | None = None
    digest: str | None = None

    def __post_init__(self) -> None:
        for value in (
            self.workspace,
            self.project,
            self.provider,
            self.kind,
            self.object_id,
        ):
            if (
                not isinstance(value, str)
                or not _NAME.fullmatch(value)
                or value in (".", "..")
            ):
                raise ValueError("Invalid reference")
        for value in (self.revision, self.subtarget):
            if value is not None and (
                not isinstance(value, str) or not _NAME.fullmatch(value)
            ):
                raise ValueError("Invalid subtarget or revision")
        if (self.digest is None) != (self.revision is None):
            raise ValueError("A citation needs both revision and evidence digest")
        if self.digest is not None and (
            not isinstance(self.digest, str)
            or not re.fullmatch("[0-9a-f]{64}", self.digest)
        ):
            raise ValueError("Invalid evidence digest")

    @property
    def mode(self) -> str:
        return "live" if self.revision is None else "pinned"

    def encode(self) -> str:
        data = json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        return _PREFIX + base64.urlsafe_b64encode(data).decode().rstrip("=")

    @classmethod
    def decode(cls, value: str) -> Ref:
        if (
            not isinstance(value, str)
            or len(value) > 2048
            or not value.startswith(_PREFIX)
        ):
            raise ValueError("Unsupported reference")
        try:
            data = value.removeprefix(_PREFIX)
            fields = json.loads(
                base64.b64decode(
                    data + "=" * (-len(data) % 4), altchars=b"-_", validate=True
                )
            )
            result = cls(**fields)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValueError("Invalid reference") from exc
        if result.encode() != value:
            raise ValueError("Noncanonical reference")
        return result


@dataclass(frozen=True, slots=True)
class Location:
    reference: Ref
    pane: str
    caret: int = 0
    selection: tuple[str, ...] = ()


class Trail:
    """Return locations carry no data. Always resolve again when going back."""

    def __init__(self, workspace: str, project: str):
        self.scope = workspace, project
        self._locations: list[Location] = []

    def push(self, location: Location) -> None:
        ref = location.reference
        if (
            self.scope != (ref.workspace, ref.project)
            or location.caret < 0
            or len(location.selection) > 16
        ):
            raise ValueError("Return location out of scope")
        self._locations = (self._locations + [location])[-32:]

    def back(self) -> Location:
        if not self._locations:
            raise ValueError("No previous location")
        return self._locations.pop()
