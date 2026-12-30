"""Optional typed view wiring for passive packages. Inspection cannot call a provider."""

from __future__ import annotations

import os
import re
import stat
import tomllib
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..local_files import canonical, decode, digest, key

__all__ = ("Definition", "Layout", "Ports", "read_layout", "read_snapshot")
Document = dict[str, Any]
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_ID = re.compile(r"(?:source|component|panel|app|action)\.[a-z][a-z0-9_-]{0,63}")
_PACKAGE = re.compile(r"[a-z][a-z0-9_-]{0,47}(?:\.[a-z][a-z0-9_-]{0,47}){1,3}")
_PATH = re.compile(
    r"(?:[a-z][a-z0-9_-]{0,63}/)?[a-z][a-z0-9_.-]{0,80}\.(?:toml|json|ndjson)"
)
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")
_FILE_LIMIT = 65536
_DOCUMENT_LIMIT = 524288


def _name(pattern: re.Pattern[str], value: Any) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("Invalid declaration identifier")
    return value


def _record(value: Any, fields: set[str]) -> Document:
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError("Invalid declaration")
    return value


def _array(value: Any, *, empty: bool = False) -> list:
    if not isinstance(value, list) or len(value) > 32 or (not value and not empty):
        raise ValueError("Expected a bounded declaration list")
    return value


@dataclass(frozen=True, slots=True)
class Ports:
    """The caller supplies the versioned contracts it can actually render."""

    inputs: tuple[tuple[str, str], ...]
    outputs: tuple[tuple[str, str], ...]

    @classmethod
    def of(cls, inputs: Mapping[str, str], outputs: Mapping[str, str]) -> Ports:
        return cls(tuple(sorted(inputs.items())), tuple(sorted(outputs.items())))


@dataclass(frozen=True, slots=True)
class Definition:
    id: str
    path: str
    public: bool
    strategy: str
    ports: Ports
    source: bytes

    def parameters(self) -> Document:
        return decode(self.source)["config"]


@dataclass(frozen=True, slots=True)
class Layout:
    package: str
    version: str
    title: str
    home: str
    digest: str
    definitions: tuple[Definition, ...]
    aliases: tuple[tuple[str, str], ...]
    resources: tuple[tuple[str, bytes], ...]

    manifest: bytes

    def files(self) -> dict[str, bytes]:
        """The exact source inventory including the passive manifest and resources."""
        return {
            "plugin.toml": self.manifest,
            **{entry.path: entry.source for entry in self.definitions},
            **dict(self.resources),
        }

    def resolve(self, identity: str, *, public: bool = True) -> Definition:
        hits = [
            item
            for item in self.definitions
            if item.id == identity and (item.public or not public)
        ]
        if len(hits) != 1:
            raise ValueError("Unavailable contribution")
        return hits[0]

    def route(self, location: str) -> tuple[str, str | None]:
        """Old locations map inside a view. The owner still resolves every record."""
        if location in (self.home, ""):
            return self.home, None
        target = dict(self.aliases).get(location)
        if target is not None:
            return self.home, target
        entry = self.resolve(location)
        if not entry.id.startswith(("app.", "panel.")):
            raise ValueError("Not a view")
        return entry.id, None

    def inspect(self) -> Document:
        return {
            "package": self.package,
            "version": self.version,
            "title": self.title,
            "digest": self.digest,
            "home": self.home,
            "aliases": dict(self.aliases),
            "declarations": [
                {
                    "id": item.id,
                    "public": item.public,
                    "path": item.path,
                    "strategy": item.strategy,
                    "inputs": dict(item.ports.inputs),
                    "outputs": dict(item.ports.outputs),
                    "digest": digest(item.source),
                }
                for item in self.definitions
            ],
            "resources": {path: digest(value) for path, value in self.resources},
        }

    def wires(self, location: str) -> tuple[tuple[str, dict[str, str]], ...]:
        """Resolve an ordered graph. Only outputs of earlier declarations are available."""
        node = self.resolve(self.route(location)[0])
        ports: dict[str, str] = {}
        mounted: set[str] = set()
        graph = []
        config = _record(node.parameters(), {"mounts", "surfaces"})
        surfaces = _array(config["surfaces"])
        if any(v not in ("desktop", "rex", "tui") for v in surfaces) or len(
            set(surfaces)
        ) != len(surfaces):
            raise ValueError("Unsupported surface")
        for slot in _array(config["mounts"]):
            _record(slot, {"use", "bind"})
            name = _name(_ID, slot["use"])
            if name in mounted or name.startswith(("app.", "panel.")):
                raise ValueError("Duplicate or recursive mount")
            mounted.add(name)
            entry = self.resolve(name, public=False)
            required = dict(entry.ports.inputs)
            bindings = _record(slot["bind"], set(required))
            for field, source in bindings.items():
                if not isinstance(source, str) or ports.get(source) != required[field]:
                    raise ValueError("Unknown or incompatible port")
            for name_out, unit in entry.ports.outputs:
                ports[f"{name}/{name_out}"] = unit
            graph.append((name, bindings))
        return tuple(graph)


def _definition(item: Document, raw: bytes, ports: Mapping[str, Ports]) -> Definition:
    identity = _name(_ID, item["id"])
    body = _record(decode(raw), {"strategy", "inputs", "outputs", "config"})
    kind = body["strategy"]
    contract = ports.get(kind) if isinstance(kind, str) else None
    if (
        contract is None
        or kind.split(".", 1)[0] != identity.split(".", 1)[0]
        or body["inputs"] != dict(contract.inputs)
        or body["outputs"] != dict(contract.outputs)
        or not isinstance(body["config"], dict)
        or type(item["public"]) is not bool
    ):
        raise ValueError("Unsupported rendering contract")
    canonical(body)
    return Definition(identity, item["path"], item["public"], kind, contract, raw)


def _parse(read: Callable[[str], bytes], ports: Mapping[str, Ports]) -> Layout:
    manifest = read("plugin.toml")
    doc = _record(
        tomllib.loads(manifest.decode()),
        {"id", "version", "sdk_api", "kind", "app", "declarations", "resources"},
    )
    if (
        type(doc["sdk_api"]) is not int
        or doc["sdk_api"] != 2
        or doc["kind"] != "multi_client"
    ):
        raise ValueError("Expected a passive multi-client declaration")
    package = _name(_PACKAGE, doc["id"])
    version = _name(_VERSION, doc["version"])
    app = _record(doc["app"], {"title", "home", "aliases"})
    title = app["title"]
    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > 128
        or not title.isprintable()
    ):
        raise ValueError("Invalid app title")
    home = _name(_ID, app["home"])
    if (
        not home.startswith("app.")
        or not isinstance(app["aliases"], dict)
        or len(app["aliases"]) > 8
    ):
        raise ValueError("Invalid application route")
    aliases = tuple((_name(_NAME, k), _name(_ID, v)) for k, v in app["aliases"].items())
    entries = []
    for item in _array(doc["declarations"]):
        _record(item, {"id", "public", "path"})
        path = _name(_PATH, item["path"])
        if not path.endswith(".json"):
            raise ValueError("Expected a JSON declaration")
        entries.append(_definition(item, read(path), ports))
    if len({item.id for item in entries}) != len(entries):
        raise ValueError("Duplicate declaration")
    assets = tuple(
        (path, read(_name(_PATH, path)))
        for path in _array(doc["resources"], empty=True)
    )
    hashes = {"plugin.toml": digest(manifest)}
    hashes.update({e.path: digest(e.source) for e in entries})
    hashes.update({path: digest(data) for path, data in assets})
    layout = Layout(
        package,
        version,
        title,
        home,
        key(hashes),
        tuple(entries),
        aliases,
        assets,
        manifest,
    )
    names = {name for name, _ in layout.wires(home)}
    if any(
        target not in names or not target.startswith("component.")
        for _, target in aliases
    ):
        raise ValueError("Legacy route has no destination in the home view")
    for entry in entries:
        if entry.id.startswith(("app.", "panel.")):
            layout.wires(entry.id)
    return layout


def read_snapshot(files: Mapping[str, bytes], contracts: Mapping[str, Ports]) -> Layout:
    """Apply the folder reader's limits and require exact membership in an archive."""
    if not 1 <= len(files) <= 65:
        raise ValueError("Invalid view inventory")
    consumed = 0
    names: set[str] = set()

    def take(path: str) -> bytes:
        nonlocal consumed
        raw = files.get(path)
        if path in names or not isinstance(raw, bytes) or len(raw) > _FILE_LIMIT:
            raise ValueError("Missing, repeated or oversized view file")
        names.add(path)
        consumed += len(raw)
        if consumed > _DOCUMENT_LIMIT:
            raise ValueError("View package exceeds limit")
        return raw

    try:
        result = _parse(take, contracts)
    except (RecursionError, OverflowError) as error:
        raise ValueError("Invalid package") from error
    if names != set(files):
        raise ValueError("Undeclared view source")
    return result


def read_layout(root: Path, contracts: Mapping[str, Ports]) -> Layout:
    """Read each declared file once under a pinned directory. No walking or imports."""
    consumed = 0
    names: set[str] = set()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as stack:
        directory = os.open(root, flags | os.O_DIRECTORY)
        stack.callback(os.close, directory)

        def read(path: str) -> bytes:
            nonlocal consumed
            if path in names:
                raise ValueError("Duplicate declaration path")
            names.add(path)
            with ExitStack() as files:
                parent = directory
                folder, sep, filename = path.partition("/")
                if sep:
                    parent = os.open(folder, flags | os.O_DIRECTORY, dir_fd=directory)
                    files.callback(os.close, parent)
                else:
                    filename = folder
                fd = os.open(filename, flags, dir_fd=parent)
                stream = files.enter_context(os.fdopen(fd, "rb"))
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_size > _FILE_LIMIT
                ):
                    raise ValueError("Expected a bounded regular file")
                data = stream.read(_FILE_LIMIT + 1)
                consumed += len(data)
                if len(data) != info.st_size or consumed > _DOCUMENT_LIMIT:
                    raise ValueError("Package changed or exceeds limit")
                return data

        try:
            return _parse(read, contracts)
        except (RecursionError, OverflowError) as error:
            raise ValueError("Invalid package") from error
