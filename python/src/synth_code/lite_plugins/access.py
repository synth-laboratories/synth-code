"""What a plugin's manifest says it may reach, and what a newer one adds."""

from __future__ import annotations

import json
from dataclasses import dataclass

__all__ = ["Access", "AccessUnreadable"]

DESCRIPTIVE = frozenset({"id", "name", "group", "version", "command", "cli", "mcp"})


class AccessUnreadable(ValueError):
    """A manifest whose access is not known. Nobody can have approved it."""


@dataclass(frozen=True, slots=True)
class Access:
    network: bool
    models: frozenset[str]
    requires: frozenset[str]

    @classmethod
    def decode(cls, raw: bytes) -> Access:
        try:
            body = json.loads(raw)
        except ValueError as error:
            raise AccessUnreadable("the manifest is not JSON") from error
        if not isinstance(body, dict):
            raise AccessUnreadable("the manifest is not an object")
        if unknown := body.keys() - DESCRIPTIVE - {"network", "inference", "requires"}:
            raise AccessUnreadable(f"the manifest has an unknown field {min(unknown)}")
        network, models, requires = body.get("network"), body.get("inference", []), body.get("requires")
        if type(network) is not bool:
            raise AccessUnreadable("the manifest does not say whether it uses the network")
        for names in (models, requires):
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                raise AccessUnreadable("the manifest has a list that is not names")
        return cls(network, frozenset(models), frozenset(requires))

    def beyond(self, approved: Access) -> tuple[str, ...]:
        """What this access has and APPROVED does not, in words for the screen."""
        return (
            *(("network",) if self.network and not approved.network else ()),
            *(f"{name.capitalize()} models" for name in sorted(self.models - approved.models)),
            *sorted(self.requires - approved.requires),
        )
