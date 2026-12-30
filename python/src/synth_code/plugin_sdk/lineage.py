"""Optional copy contracts. Only the owner supplies source, rights and synthetic inputs.

A proposal cannot access the provider or a live binding. Changes to a library
never write to an ancestor, even when a user accepts a selective upstream change.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from typing import Any

from ..local_files import canonical, decode, digest, key

__all__ = (
    "Dependency",
    "Export",
    "Origin",
    "Project",
    "identifier",
    "revision",
    "title",
)

Document = dict[str, Any]
_SHA = re.compile(r"[a-f0-9]{64}")
_LICENSE = "Apache-2.0"


def identifier(value: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*", value)
        or len(value) > 64
    ):
        raise ValueError("Invalid package or contribution identity")
    return value


def revision(value: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("Expected a pinned revision")
    return value


def title(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or len(value) > 80
    ):
        raise ValueError("Invalid contribution title")
    return value


def _version(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}", value, flags=re.ASCII
    ):
        raise ValueError("Expected a stable release")


def _freeze(document: Document) -> bytes:
    if not isinstance(document, dict) or not document:
        raise ValueError("Expected a definition")
    data = canonical(document)
    if len(data) > 32768:
        raise ValueError("Oversized declaration")
    return data


@dataclass(frozen=True, slots=True)
class Dependency:
    package: str
    version: str
    digest: str
    license: str

    def __post_init__(self) -> None:
        identifier(self.package)
        _version(self.version)
        revision(self.digest)
        if not isinstance(self.license, str) or len(self.license) > 48:
            raise ValueError("Invalid license")


@dataclass(frozen=True, slots=True)
class Origin:
    provider: Dependency
    export: str
    schema_digest: str
    dependencies: tuple[Dependency, ...] = ()

    def __post_init__(self) -> None:
        identifier(self.export)
        revision(self.schema_digest)
        packages = {self.provider.package, *(d.package for d in self.dependencies)}
        if len(packages) != len(self.dependencies) + 1 or len(packages) > 17:
            raise ValueError("Invalid or cyclic export dependencies")

    @property
    def redistributable(self) -> bool:
        # This format carries only the included license and notice.
        return all(
            dep.license == _LICENSE for dep in (self.provider, *self.dependencies)
        )

    @classmethod
    def parse(cls, data: Document) -> Origin:
        if data.keys() != {"provider", "export", "schema_digest", "dependencies"}:
            raise ValueError("Invalid origin")
        return cls(
            Dependency(**data["provider"]),
            data["export"],
            data["schema_digest"],
            tuple(Dependency(**raw) for raw in data["dependencies"]),
        )


@dataclass(frozen=True, slots=True)
class Export:
    """Owner-side return value. Denied copies can expose metadata only."""

    origin: Origin
    source: bytes | None = None
    schema: bytes | None = None
    example: bytes | None = None

    @classmethod
    def publish(
        cls,
        origin: Origin,
        *,
        source: Document,
        schema: Document,
        example: Document,
        allowed: bool,
    ) -> Export:
        if not allowed or not origin.redistributable:
            return cls(origin)
        if key(schema) != origin.schema_digest:
            raise ValueError("Schema revision changed")
        return cls(origin, _freeze(source), _freeze(schema), _freeze(example))

    def inspect(self) -> Document:
        if (
            self.source is None
            or self.schema is None
            or self.example is None
            or not self.origin.redistributable
        ):
            return {
                "package": self.origin.provider.package,
                "export": self.origin.export,
                "operations": [],
            }
        return {
            "upstream": asdict(self.origin),
            "operations": ["inspect", "fork"],
            "definition": decode(self.source),
            "schema": decode(self.schema),
            "example": decode(self.example),
        }

    def fork(
        self, package: str, name: str, edits: Document, *, version: str = "0.1.0"
    ) -> Project:
        if (
            self.source is None
            or self.schema is None
            or self.example is None
            or not self.origin.redistributable
        ):
            raise ValueError("Restricted export or unresolved license")
        original = decode(self.source)
        if not edits.keys() <= original.keys():
            raise ValueError("Choose declared source properties")
        return Project(
            package,
            name,
            version,
            self.origin,
            self.source,
            _freeze({**original, **edits}),
            self.schema,
            self.example,
        )


@dataclass(frozen=True, slots=True)
class Project:
    package: str
    name: str
    version: str
    origin: Origin
    base: bytes
    source: bytes
    schema: bytes
    example: bytes
    previous: str | None = None

    def __post_init__(self) -> None:
        identifier(self.package)
        identifier(self.name)
        _version(self.version)
        if self.package in {
            self.origin.provider.package,
            *(d.package for d in self.origin.dependencies),
        }:
            raise ValueError("Choose an independent package identity")
        if not self.origin.redistributable or self.origin.schema_digest != digest(
            self.schema
        ):
            raise ValueError("Unresolved license or changed schema")
        for data in (self.base, self.source, self.schema, self.example):
            if len(data) > 32768 or _freeze(decode(data)) != data:
                raise ValueError("Expected bounded canonical source")
        if self.previous is not None:
            revision(self.previous)
        if decode(self.base).keys() != decode(self.source).keys():
            raise ValueError("Unknown source properties")

    def lock(self) -> Document:
        return {
            "format": "synth.copy.v1",
            "package": self.package,
            "version": self.version,
            "contribution": self.name,
            "upstream": asdict(self.origin),
            "base": digest(self.base),
            "definition": digest(self.source),
            "example": digest(self.example),
            "previous": self.previous,
        }

    def changes(self) -> Document:
        base, current = decode(self.base), decode(self.source)
        return {
            k: {"before": base[k], "after": current[k]}
            for k in base
            if key(base[k]) != key(current[k])
        }

    def compare(self, release: Export) -> Document:
        previous = self.origin
        fresh = release.origin
        if (
            fresh.export != previous.export
            or fresh.provider.package != previous.provider.package
            or fresh.schema_digest != previous.schema_digest
            or fresh.dependencies != previous.dependencies
            or not fresh.redistributable
            or release.source is None
            or release.schema != self.schema
        ):
            raise ValueError("Unavailable or incompatible upstream release")
        before, local, upstream = map(decode, (self.base, self.source, release.source))
        if upstream.keys() != before.keys():
            raise ValueError("Incompatible source fields")
        rows = {}
        for name in before:
            old, ours, theirs = map(key, (before[name], local[name], upstream[name]))
            if old != theirs and ours != theirs:
                rows[name] = {
                    "base": before[name],
                    "ours": local[name],
                    "theirs": upstream[name],
                    "conflict": ours != old,
                }
        return {
            "from": self.lock(),
            "to": asdict(fresh),
            "changes": rows,
            "upstream": digest(release.source),
        }

    def propose_merge(
        self, release: Export, fields: tuple[str, ...], *, version: str, comparison: str
    ) -> Project:
        report = self.compare(release)
        if comparison != key(report) or release.source is None:
            raise ValueError("Stale or missing comparison")
        changes = report["changes"]
        if (
            not fields
            or len(set(fields)) != len(fields)
            or version == self.version
            or any(name not in changes or changes[name]["conflict"] for name in fields)
        ):
            raise ValueError("Missing or conflicting change")
        # Pin the real new release. Unselected changes remain local overrides.
        # The previous lock can still be inspected in the original archive.
        edits = {name: changes[name]["theirs"] for name in fields}
        return replace(
            self,
            version=version,
            source=_freeze({**decode(self.source), **edits}),
            base=release.source,
            origin=release.origin,
            previous=key(self.lock()),
        )
