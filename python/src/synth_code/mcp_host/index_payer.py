"""Who pays for a hosted Index call: what the Index server answers, and how an approval card says it.

The server that will make the call is asked, because it alone holds the sign-in that pays. Its
answer goes to the runtime, which writes it into the card's digest-bound summary. The model
neither writes it nor sees it. This module imports no MCP SDK: the terminal reads cards with it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Final, Literal, TypeAlias

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError

__all__ = ("PAYER_URI", "IndexPayer", "Payer", "UnknownPayer", "card_lines", "payer_json", "read_json", "source_lines", "to_wire")

PAYER_URI: Final = "synth-index://payer"
# The end of a name that `index_sources` gives (synth_index/sources.py). It tells two equal titles apart.
_HANDLE: Final = re.compile(r" \[s-[0-9a-f]{10}\]\Z")
_STRICT = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


@dataclass(frozen=True, slots=True)
class Payer:
    """The organization that is charged and keeps the question, and the person who is signed in to it."""

    __pydantic_config__ = _STRICT

    organization: str
    org_id: str
    person: str | None
    kind: Literal["named"] = "named"


@dataclass(frozen=True, slots=True)
class UnknownPayer:
    """The organization could not be read. ``cause`` never carries a token."""

    __pydantic_config__ = _STRICT

    cause: str
    kind: Literal["unknown"] = "unknown"


IndexPayer: TypeAlias = Payer | UnknownPayer
_PAYER: TypeAdapter[IndexPayer] = TypeAdapter(Annotated[IndexPayer, Field(discriminator="kind")])


def payer_json(payer: IndexPayer) -> str:
    return _PAYER.dump_json(payer).decode()


def read_json(text: str) -> IndexPayer:
    return _PAYER.validate_json(text)


def to_wire(payer: IndexPayer) -> dict[str, str | None]:
    return _PAYER.dump_python(payer)


def card_lines(wire: object, shown: Callable[[str], str]) -> tuple[str, str]:
    """The two rows of a paid call's card. A row that cannot name the organization says that it cannot."""
    try:
        payer = read_json(json.dumps(wire))
    except ValidationError:
        payer = UnknownPayer("the card holds no readable answer")
    match payer:
        case Payer(organization, org_id, person):
            return shown(f"Pays, and can read this call: {organization} ({org_id})"), shown(f"Signed in as: {person or 'not stated'}")
        case UnknownPayer(cause):
            return (
                shown(f"Who pays is not known. The organization could not be read ({cause})."),
                "If you approve, the organization that is signed in then pays.",
            )


def source_lines(names: object, shown: Callable[[str], str], does: str = "Searches only") -> tuple[str, ...]:
    """The rows for the sources that a call names. The host has checked each name against Core's list before the card."""
    if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
        return (shown(f"{does} (not readable): {json.dumps(names, ensure_ascii=False)}"),)
    titles = [_HANDLE.sub("", name) for name in names]
    rows = titles if len(set(titles)) == len(titles) else names
    return f"{does}:", *(shown(f"  {row}") for row in rows)
