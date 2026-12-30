"""One write to an outside service that an agent asks for and a person allows (SUB-1527).

Actor: Core asks, and never writes itself. Operation: push one branch, open an issue or a pull request, or comment.
Resource: one repository on GitHub. Authority: the project's rule and the content checks refuse, and nobody's yes
changes that. What is left waits for the person's yes to a card, and the yes holds for exactly this destination and
this content. `outside_push` and `outside_post` make the write; `src/outside_write.rs` keeps the card and the yes.
"""

from __future__ import annotations

import re
import socket
import ssl
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, fields
from enum import StrEnum
from pathlib import Path
from typing import Final

from .egress_address import open_public
from .key_host import host_tls
from .key_refusal import KeyFault, KeyRefused
from .key_rule import KeyRule
from .key_services import SERVICES, is_repo
from .key_store import KeyInvalid, KeyStore, StoreFailed, check_key

__all__ = ("GITHUB", "Exact", "Kind", "NotKnown", "Permission", "Prepared", "Write", "WriteCode", "WriteRefused", "write_of")

GITHUB: Final = SERVICES["github"]
_BRANCH: Final = re.compile(r"(?!refs/)[A-Za-z0-9_][A-Za-z0-9_+#-]*(?:[./][A-Za-z0-9_+#-]+)*")
_TITLE: Final = 256  # what GitHub takes
_MARK: Final = re.compile(r"[0-9a-f]{32}")
_COMMIT: Final = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class WriteCode(StrEnum):
    INVALID = "outside_write_invalid"
    NOTHING_NEW = "outside_write_nothing_new"
    CHANGED = "outside_write_changed"  # the content or the place is not what the person allowed
    BEHIND = "outside_write_behind"
    REFUSED = "outside_write_refused"  # by the service
    TOO_LARGE = "outside_write_too_large"
    NOT_SENT = "outside_write_not_sent"  # it was cut off before anything left
    UNREADABLE = "outside_write_unreadable"


class WriteRefused(ValueError):
    """Nothing was written."""

    def __init__(self, code: WriteCode, cause: str) -> None:
        self.code, self.cause = code, cause
        super().__init__(f"{code.value}: {cause}")


class NotKnown(Exception):
    """The write began, and no answer says how it ended. It is not sent again."""


class Kind(StrEnum):
    PUSH = "push"
    ISSUE = "issue"
    COMMENT = "comment"
    PULL = "pull"


_NEEDS: Final[Mapping[Kind, frozenset[str]]] = {
    Kind.PUSH: frozenset({"branch"}), Kind.ISSUE: frozenset({"title", "body"}), Kind.COMMENT: frozenset({"number", "body"}),
    Kind.PULL: frozenset({"branch", "base", "title", "body"}),
}


@dataclass(frozen=True, slots=True)
class Write:
    """What the agent asks for. BRANCH is the project's own for a push, and it has the same name on GitHub."""

    kind: Kind
    repo: str
    branch: str | None = None
    base: str | None = None
    number: int | None = None
    title: str | None = None
    body: str | None = None

    def __post_init__(self) -> None:
        given = {name for name in ("branch", "base", "number", "title", "body") if getattr(self, name) is not None}
        if given != _NEEDS[self.kind]:
            raise _invalid(f"{self.kind.value} takes {', '.join(sorted(_NEEDS[self.kind]))} and nothing else")
        if not is_repo(self.repo) or self.repo.endswith(".git"):
            raise _invalid("repo is one repository on GitHub, as owner/name")
        if any(name is not None and (not _BRANCH.fullmatch(name) or name.endswith(".lock") or ".lock/" in name)
               for name in (self.branch, self.base)):
            raise _invalid("a branch has a plain name, such as fix/title")
        if self.number is not None and (type(self.number) is not int or self.number < 1):
            raise _invalid("number is that of an issue or a pull request")
        if self.title is not None and not (self.title.strip() and self.title.isprintable() and len(self.title) <= _TITLE):
            raise _invalid(f"a title is one line of at most {_TITLE} characters")
        if self.body is not None and self.kind is Kind.COMMENT and not self.body.strip():
            raise _invalid("a comment has text")


def _invalid(cause: str) -> WriteRefused:
    return WriteRefused(WriteCode.INVALID, cause)


@dataclass(frozen=True, slots=True)
class Exact:
    """What the person's yes holds for. MARK names this one request. A push has the COMMIT that goes out and the one
    that the branch had BEFORE, None for a new branch."""

    write: Write
    mark: str
    commit: str | None = None
    before: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mark, str) or not _MARK.fullmatch(self.mark):
            raise _invalid("mark is a 32-character hexadecimal id")
        for field_name, value in (("commit", self.commit), ("before", self.before)):
            if value is not None and (not isinstance(value, str) or not _COMMIT.fullmatch(value)):
                raise _invalid(f"{field_name} is a git commit hash")

    def wire(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def of_wire(cls, raw: Mapping[str, object]) -> Exact:
        if raw.keys() != {field.name for field in fields(cls)}:
            raise _invalid("the stored request has other fields")
        return cls(**{**raw, "write": write_of(raw["write"])})


def write_of(raw: object) -> Write:
    """Raises WriteRefused."""
    if not isinstance(raw, dict) or not raw.keys() <= {field.name for field in fields(Write)}:
        raise _invalid("unknown fields")
    texts = [raw.get(name) for name in ("repo", "branch", "base", "title", "body")]
    if raw.get("kind") not in set(Kind) or not all(text is None or isinstance(text, str) for text in texts):
        raise _invalid(f"kind is one of {', '.join(Kind)}")
    return Write(**{**raw, "kind": Kind(raw["kind"])})


@dataclass(frozen=True, slots=True)
class Prepared:
    """One write that may be asked for, as the card shows it."""

    exact: Exact
    title: str
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Permission:
    """What makes the write: the person's key and the project's rule. No agent has it."""

    rule: KeyRule
    store: KeyStore
    claims: Path
    dial: Callable[[str, int], socket.socket] = open_public
    tls: Callable[[], ssl.SSLContext] = host_tls
    git: str = "https://github.com"

    def key(self) -> str:
        """The key now, so that one which was taken away is not used. Raises KeyRefused."""
        try:
            if (key := self.store.get(GITHUB.id)) is None:
                raise KeyRefused(KeyFault.KEY_MISSING, GITHUB.name, f"synth-code command-keys add {GITHUB.id}")
            return check_key(key)
        except (StoreFailed, KeyInvalid):
            raise KeyRefused(KeyFault.STORE_FAILED, GITHUB.name) from None
