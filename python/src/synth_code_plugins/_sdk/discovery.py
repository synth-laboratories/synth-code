"""Entry points supplied by the Synth Code wheel or its source checkout."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from importlib.metadata import (
    EntryPoint,
    PackageNotFoundError,
    distribution,
    entry_points,
)
from itertools import islice
from pathlib import Path

_PACK_LIMIT = 16
_DISTRIBUTION = "synth-code"


class BundledEntriesMissing(LookupError):
    """No synth-code distribution on sys.path declares the requested entry-point group.

    The usual cause is stale metadata (for example an ignored ``synth_code.egg-info``
    in a source checkout) earlier on ``sys.path`` than the installed wheel's
    ``dist-info``; ``resolved`` names the metadata the import system actually found.
    """

    def __init__(self, group: str, resolved: str) -> None:
        self.group = group
        self.resolved = resolved
        super().__init__(
            f"bundled_entries_missing: no {_DISTRIBUTION} distribution provides entry-point "
            f"group {group!r}; distribution({_DISTRIBUTION!r}) resolved to {resolved}"
        )


def bundled_entries(group: str) -> Iterator[EntryPoint]:
    checkout = Path(__file__).resolve().parents[2] / "pyproject.toml"
    # The adjacent manifest is available to the development launcher and the test harness.
    if checkout.is_file():
        yield from checkout_entries(checkout, group)
        return
    yield from installed_entries(group)


def checkout_entries(manifest: Path, group: str) -> Iterator[EntryPoint]:
    with manifest.open("rb") as stream:
        groups = tomllib.load(stream)["project"].get("entry-points", {})
    declared = groups.get(group)
    if not declared:
        raise BundledEntriesMissing(group, str(manifest))
    for name, target in islice(declared.items(), _PACK_LIMIT):
        yield EntryPoint(name, target, group)


def installed_entries(group: str) -> Iterator[EntryPoint]:
    """Yield the group's entry points from installed synth-code metadata, or refuse."""
    found = [
        point
        for point in islice(entry_points(group=group), _PACK_LIMIT)
        if point.dist is not None
        and point.dist.metadata["Name"].lower() == _DISTRIBUTION
    ]
    if not found:
        raise BundledEntriesMissing(group, _resolved_metadata())
    yield from found


def _resolved_metadata() -> str:
    try:
        dist = distribution(_DISTRIBUTION)
    except PackageNotFoundError:
        return "no installed distribution"
    located = getattr(dist, "_path", None)
    return str(located) if located is not None else repr(dist)
