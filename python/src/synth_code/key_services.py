"""Which services the key broker knows, and what a card can allow with each key (SUB-1526).

A grant is `openai.ask` or, for GitHub, `github.read:owner/repo`: one service, one named action and, where a key
reaches many places, the one place. `schema/key_services.json` says which requests an action is; the runtime reads
the same file (`src/command_keys.rs`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from importlib.resources import files
from types import MappingProxyType
from typing import Final

__all__ = ("SERVICES", "Action", "Body", "Grant", "GrantInvalid", "Service", "grants_of", "is_repo", "words")

_SCHEMA: Final = "synth.key-services.v1"
_REPO: Final = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")


class GrantInvalid(ValueError):
    """The text names nothing that a card can allow."""


class Body(StrEnum):
    NONE = "none"  # the request has none
    ANY = "any"
    MODEL = "model"  # a question to a model, which `key_model_body` reads
    AGENT = "agent"  # the same from another company's agent, which may leave nothing at the company

    @property
    def asks_a_model(self) -> bool:
        return self in (Body.MODEL, Body.AGENT)


@dataclass(frozen=True, slots=True)
class Action:
    id: str
    words: str
    needs_repo: bool
    body: Body
    requests: tuple[tuple[str, tuple[str, ...]], ...]  # a method, and the parts of a path


@dataclass(frozen=True, slots=True)
class Service:
    id: str
    name: str
    host: str
    header: str
    prefix: str
    environment: Mapping[str, str]
    actions: Mapping[str, Action]


@dataclass(frozen=True, slots=True)
class Grant:
    """One action that the person allowed one command, or one agent in a box. With MODELS no other model is asked."""

    service: Service
    action: Action
    repo: str | None = None
    models: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, text: str) -> Grant:
        """Raises GrantInvalid."""
        name, colon, repo = text.partition(":")
        first, _, second = name.partition(".")
        service = SERVICES.get(first)
        action = None if service is None else service.actions.get(second)
        if service is None or action is None:
            raise GrantInvalid(f"unknown key action: {text}")
        if action.needs_repo != bool(colon) or (colon and not is_repo(repo)):
            raise GrantInvalid(f"{name} takes {'one repository, as owner/repo' if action.needs_repo else 'no place'}: {text}")
        return cls(service, action, repo if colon else None)

    def __str__(self) -> str:
        return f"{self.service.id}.{self.action.id}{'' if self.repo is None else f':{self.repo}'}"

    def allows(self, method: str, parts: tuple[str, ...]) -> bool:
        """Whether METHOD with a path of these PARTS is a request of this action."""
        return any(method == wanted and _matches(self._filled(pattern), parts) for wanted, pattern in self.action.requests)

    def _filled(self, pattern: tuple[str, ...]) -> tuple[str, ...]:
        place = () if self.repo is None else tuple(self.repo.split("/"))
        return tuple(part for each in pattern for part in (place if each == "{repo}" else (each,)))


def is_repo(text: str) -> bool:
    return _REPO.fullmatch(text) is not None and not {".", ".."} & set(text.split("/"))


def _matches(pattern: tuple[str, ...], parts: tuple[str, ...]) -> bool:
    """`*` is one part, and `**` at the end is one or more. The place of a grant is never read as a pattern: `*` is in no name."""
    if pattern[-1:] == ("**",):
        pattern, rest = pattern[:-1], parts[len(pattern) - 1:]
        if not rest:
            return False
        parts = parts[:len(pattern)]
    return len(pattern) == len(parts) and all(wanted in ("*", part) for wanted, part in zip(pattern, parts, strict=True))


def _action(raw: Mapping) -> Action:
    requests = tuple((method, tuple(path.removeprefix("/").split("/")))
                     for method, path in (line.split(" ") for line in raw["requests"]))
    return Action(raw["id"], raw["words"], raw["scope"] == "repo", Body(raw["body"]), requests)


def _load() -> Mapping[str, Service]:
    document = json.loads(files("synth_code").joinpath("schema/key_services.json").read_text("utf-8"))
    if document["schema"] != _SCHEMA:
        raise ValueError(f"key_services_schema: {document['schema']}")
    return MappingProxyType({raw["id"]: Service(
        raw["id"], raw["name"], raw["host"], raw["header"], raw["prefix"], MappingProxyType(raw["environment"]),
        MappingProxyType({each["id"]: _action(each) for each in raw["actions"]})) for raw in document["services"]})


SERVICES: Final = _load()


def grants_of(texts: Iterable[str]) -> tuple[Grant, ...]:
    """Raises GrantInvalid."""
    return tuple(Grant.parse(text) for text in texts)


def words(grants: Iterable[Grant]) -> tuple[str, ...]:
    """`Uses your GitHub key to read code, issues and pull requests in owner/repo`, for each."""
    return tuple(f"Uses your {grant.service.name} key to {grant.action.words}"
                 f"{'' if grant.repo is None else f' in {grant.repo}'}" for grant in grants)
