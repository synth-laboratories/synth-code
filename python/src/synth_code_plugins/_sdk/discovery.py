"""Entry points supplied by the Synth Code wheel or its source checkout."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from importlib.metadata import (
    EntryPoint,
    PackageNotFoundError,
    distribution,
)
from itertools import islice
from pathlib import Path

_PACK_LIMIT = 24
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
    if (checkout.parent / ".git").exists() and checkout.is_file():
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
    try:
        dist = distribution(_DISTRIBUTION)
    except PackageNotFoundError as error:
        raise BundledEntriesMissing(group, "no installed distribution") from error
    found = tuple(islice(dist.entry_points.select(group=group), _PACK_LIMIT))
    if not found:
        located = getattr(dist, "_path", None)
        raise BundledEntriesMissing(group, str(located) if located is not None else repr(dist))
    yield from found
    if (
        group == "synth_code.bundled_packs"
        and len(found) < _PACK_LIMIT
        and all(e.name != "econ" for e in found)
        and optional_econ_files()
    ):
        yield EntryPoint("econ", "synth_code_plugins.econ:PACK", group)


def optional_econ_files():
    """Only paired host builds opt into discovery of an additional Python distribution."""
    import hashlib

    if not Path(__file__).with_name("_econ_pin.py").is_file():
        return ()
    from ._econ_pin import FILES

    try:
        dist = distribution("synth-code-econ")
    except PackageNotFoundError:
        return ()
    root = Path(__file__).resolve().parents[2]
    files = []
    for item in dist.files or ():
        if item.parts[:2] != ("synth_code_plugins", "econ") or item.suffix == ".pyc":
            continue
        path = Path(item.locate())
        if (
            str(item) not in FILES
            or path.is_symlink()
            or not path.is_file()
            or path.resolve() != root / str(item)
        ):
            return ()
        if hashlib.sha256(path.read_bytes()).hexdigest() != FILES[str(item)]:
            return ()
        files.append(item)
    if {str(item) for item in files} != set(FILES):
        return ()
    return tuple(files)
