"""The links of a stored graph node, read without trust: `graph.json` can be edited by hand or by another program."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

__all__ = ("LinkFault", "LinkFaultCode", "LinkKind", "StoredLinks", "read_links")

_TEXTS = ("ref", "file", "name", "label")


class LinkKind(StrEnum):
    LEAN = "lean"
    EXPERIMENT = "experiment"
    PAPER = "paper"


class LinkFaultCode(StrEnum):
    LINKS_NOT_AN_OBJECT = "links_not_an_object"
    UNKNOWN_LINK = "unknown_link"
    LINK_NOT_AN_OBJECT = "link_not_an_object"
    INVALID_FIELD = "invalid_field"
    NO_TARGET = "no_target"


@dataclass(frozen=True, slots=True)
class LinkFault:
    """Why one link, or all links when LINK is None, cannot be read. It names types and fields, never the stored words."""

    code: LinkFaultCode
    link: LinkKind | None
    detail: str


@dataclass(frozen=True, slots=True)
class StoredLinks:
    links: dict[str, Mapping[str, Any]]
    faults: tuple[LinkFault, ...]

    def onto(self, node: Mapping[str, Any]) -> dict[str, Any]:
        """NODE with its readable links, and a `link_errors` list when some are not."""
        told = {"link_errors": [asdict(fault) for fault in self.faults]} if self.faults else {}
        return {**node, "links": self.links, **told}


def _fault(kind: LinkKind, link: object) -> LinkFault | None:
    if not isinstance(link, Mapping):
        return LinkFault(LinkFaultCode.LINK_NOT_AN_OBJECT, kind, f"the {kind} link is a {type(link).__name__}, not an object")
    for field in _TEXTS:
        if field in link and not isinstance(link[field], str):
            return LinkFault(LinkFaultCode.INVALID_FIELD, kind, f"{field} of the {kind} link is no text")
    if "line" in link and (type(link["line"]) is not int or link["line"] < 1):
        return LinkFault(LinkFaultCode.INVALID_FIELD, kind, f"line of the {kind} link is no line number")
    if not (link.get("ref") or link.get("file")):
        return LinkFault(LinkFaultCode.NO_TARGET, kind, f"the {kind} link names no target")
    return None


def read_links(node: Mapping[str, Any]) -> StoredLinks:
    """The readable links of NODE, and a fault for each other one."""
    stored = node.get("links")
    if stored is None:
        return StoredLinks({}, ())
    if not isinstance(stored, Mapping):
        detail = f"links is a {type(stored).__name__}, not an object"
        return StoredLinks({}, (LinkFault(LinkFaultCode.LINKS_NOT_AN_OBJECT, None, detail),))
    links, faults = {}, []
    if set(stored) - set(LinkKind):
        faults.append(LinkFault(LinkFaultCode.UNKNOWN_LINK, None, "links hold lean, experiment and paper only"))
    for kind in LinkKind:
        if kind.value not in stored:
            continue
        if fault := _fault(kind, stored[kind.value]):
            faults.append(fault)
        else:
            links[kind.value] = stored[kind.value]
    return StoredLinks(links, tuple(faults))
