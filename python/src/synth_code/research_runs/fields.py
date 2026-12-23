"""One strict reader for the tables of a research file or a journal entry."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import TypeVar

from .errors import ResearchCode, ResearchRefused, Stage

__all__ = ("DIGEST", "NAME", "Fields", "canonical", "digest", "load_json")

NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
DIGEST = re.compile(r"(?:sha256:)?[0-9a-f]{64}")
_LINE = 160

Item = TypeVar("Item")
Choice = TypeVar("Choice", bound=StrEnum)


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def load_json(raw: bytes, where: str, *, code: ResearchCode = ResearchCode.NOT_JSON) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError("a key appears twice")
        return found

    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError) as error:
        raise ResearchRefused(code, Stage.DECODE, f"{where}: {error}") from error


class Fields:
    """Read a table field by field, then `done` refuses whatever was not read."""

    def __init__(self, raw: object, where: str) -> None:
        if not isinstance(raw, Mapping):
            raise ResearchRefused(ResearchCode.FIELD_INVALID, Stage.DECODE, f"{where} is not a table")
        self._raw, self._where, self._read = raw, where, set[str]()

    def _bad(self, name: str, wanted: str) -> ResearchRefused:
        return ResearchRefused(ResearchCode.FIELD_INVALID, Stage.DECODE, f"{self._where}.{name} is not {wanted}")

    def has(self, name: str) -> bool:
        return name in self._raw

    def value(self, name: str) -> object:
        if name not in self._raw:
            raise ResearchRefused(ResearchCode.FIELD_MISSING, Stage.DECODE, f"{self._where} has no {name}")
        self._read.add(name)
        return self._raw[name]

    def text(self, name: str, *, most: int = _LINE) -> str:
        found = self.value(name)
        if type(found) is not str or not found.strip() or not found.isprintable() or len(found) > most:
            raise self._bad(name, f"one line of 1 to {most} characters")
        return found

    def name(self, name: str) -> str:
        return self.match(name, NAME, "a short lower-case name")

    def match(self, name: str, pattern: re.Pattern[str], wanted: str) -> str:
        found = self.value(name)
        if type(found) is not str or pattern.fullmatch(found) is None:
            raise self._bad(name, wanted)
        return found

    def digest(self, name: str) -> str:
        return self.match(name, DIGEST, "a SHA-256 digest").removeprefix("sha256:")

    def whole(self, name: str, low: int, high: int) -> int:
        found = self.value(name)
        if type(found) is not int or not low <= found <= high:
            raise self._bad(name, f"a whole number from {low} to {high}")
        return found

    def number(self, name: str) -> float:
        found = self.value(name)
        if type(found) not in (int, float) or not math.isfinite(found):
            raise self._bad(name, "a finite number")
        return float(found)

    def flag(self, name: str) -> bool:
        found = self.value(name)
        if type(found) is not bool:
            raise self._bad(name, "true or false")
        return found

    def choice(self, name: str, choices: type[Choice]) -> Choice:
        found = self.value(name)
        for choice in choices:
            if type(found) is str and choice.value == found:
                return choice
        raise self._bad(name, "one of " + ", ".join(choices))

    def table(self, name: str) -> Fields:
        return Fields(self.value(name), f"{self._where}.{name}")

    def rows(self, name: str, read: Callable[[object, str], Item], *, low: int, high: int) -> tuple[Item, ...]:
        found = self.value(name)
        if not isinstance(found, list) or not low <= len(found) <= high:
            raise self._bad(name, f"a list of {low} to {high}")
        return tuple(read(item, f"{self._where}.{name}[{index}]") for index, item in enumerate(found))

    def optional(self, name: str, read: Callable[[str], Item]) -> Item | None:
        """`null` and an absent field both mean that there is no value here."""
        if name not in self._raw or self._raw[name] is None:
            self._read.add(name)
            return None
        return read(name)

    def done(self) -> None:
        if unread := sorted(str(name) for name in self._raw.keys() - self._read):
            raise ResearchRefused(ResearchCode.FIELD_UNKNOWN, Stage.DECODE, f"{self._where} has unknown {unread[0]}")
