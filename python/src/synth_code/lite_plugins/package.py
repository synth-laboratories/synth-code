"""The plugin files inside this Synth Code, and which installed versions they replace."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .pins import PINS
from .superseded import SUPERSEDED

__all__ = ["BUNDLED", "Package", "digest_of", "folders", "sha"]

SHARED = ("cli/", "mcp/", "packages/research-core/")
ADAPTERS: Mapping[str, tuple[str, ...]] = {
    "forge": (),
    "rhodes": ("adapters/",),
    "index": ("adapters/model/",),
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def folders(plugin: str) -> tuple[str, ...]:
    return (*SHARED, *ADAPTERS[plugin], f"packages/{plugin}-lite/", f"plugins/{plugin}-lite/")


def digest_of(files: Mapping[str, str], plugin: str) -> str:
    """One digest over the names and digests of the files PLUGIN needs."""
    names = sorted((name for name in files if name.startswith(folders(plugin))), key=lambda name: PurePosixPath(name).parts)
    return sha("".join(f"{files[name]}  {name}\n" for name in names).encode())


@dataclass(frozen=True, slots=True)
class Package:
    source: Path
    pins: Mapping[str, str]
    # Plugin digests of earlier versions. A digest that is neither here nor current belongs to a newer Synth Code.
    superseded: AbstractSet[str]

    def files(self, plugin: str) -> tuple[str, ...]:
        """The pinned files one plugin needs when it is installed alone."""
        return tuple(name for name in self.pins if name.startswith(folders(plugin)))

    def digest(self, plugin: str) -> str:
        return digest_of(self.pins, plugin)

    @property
    def version(self) -> str:
        """One digest for everything this package can install."""
        return sha("".join(f"{digest}  {name}\n" for name, digest in sorted(self.pins.items())).encode())


BUNDLED = Package(Path(__file__).resolve().parent / "source", PINS, SUPERSEDED)
