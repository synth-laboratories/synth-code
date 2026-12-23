"""Which Rex pane an action came from, and which Synth Code session that pane shows."""
from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .rex_actions import RexActionRefused
from .rex_environment import rex_environment
from .rex_layers import RexLayerClient, RexLayerError
from .rex_protocol import (
    RexProtocolRefused,
    decode_resume_run,
    validate_unix_endpoint,
)

if TYPE_CHECKING:
    from .companion.state import Session

__all__ = ["Owner", "Place", "Scope", "owner_from_records", "rex_client"]

_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_RECORDS = "com.superlogical.terminal.program_resume_records"


def _identifier(value: object, kind: str) -> str:
    if type(value) is not str or not re.fullmatch(f"{kind}:{_ID}", value):
        raise RexActionRefused("invalid_scope", "scope", f"A full {kind} ID is required")
    return value


@dataclass(frozen=True, slots=True)
class Place:
    """One pane of one local Rex server."""

    session: str
    block: str
    server: str | None = None

    @classmethod
    def of(cls, session: object, block: object, server: object = None) -> Place:
        if server is not None:
            try:
                validate_unix_endpoint(server)
            except RexProtocolRefused as error:
                raise RexActionRefused("invalid_server", "scope", str(error), cause=error.code) from error
        return cls(_identifier(session, "session"), _identifier(block, "block"), server)


@dataclass(frozen=True, slots=True)
class Owner:
    """The Synth Code session in a pane, as Rex itself trusts it."""

    state: Path
    run: str
    workspace: Path


def rex_client(server: str | None) -> RexLayerClient:
    return RexLayerClient(server=server, environ=rex_environment())


def owner_from_records(reply: Mapping[str, object]) -> Owner:
    """Any program can print a resume record. Only one that a Rex trust rule accepted names a session."""
    rows = reply.get("records")
    chosen = [row for row in rows if isinstance(row, dict) and row.get("chosen")] if isinstance(rows, list) else []
    if len(chosen) != 1 or chosen[0].get("program") != "synth-code":
        raise RexActionRefused("session_absent", "scope", "This pane does not show a Synth Code session")
    if chosen[0].get("trusted") is not True:
        raise RexActionRefused("session_untrusted", "scope", "Rex does not trust this pane's Synth Code session")
    command, cwd = chosen[0].get("command"), chosen[0].get("cwd")
    match command:
        case [_, *server, "--state", str(state), "--run", str(run), "attach"] if server[:1] in ([], ["--rex-server"]):
            pass
        case [_, *server, "--state", str(state), "--rex-run-hex", str(first), str(second), "attach"] if server[:1] in (
                [], ["--rex-server"]):
            try:
                run = decode_resume_run((first, second))
            except ValueError as error:
                raise RexActionRefused("session_record_invalid", "scope", "The pane's session record is damaged",
                                       cause=str(error)) from error
        case _:
            raise RexActionRefused("session_record_invalid", "scope", "The pane's session record is damaged")
    if not os.path.isabs(state) or type(cwd) is not str or not os.path.isabs(cwd):
        raise RexActionRefused("session_record_invalid", "scope", "The pane's session record has no folder")
    return Owner(Path(state), run, Path(cwd))


@dataclass(frozen=True, slots=True)
class Scope:
    """Everything one action may touch: one pane, its server and the session that pane shows."""

    place: Place
    rex: RexLayerClient

    @classmethod
    def at(cls, place: Place) -> Scope:
        return cls(place, rex_client(place.server))

    def owner(self) -> Owner:
        try:
            reply = self.rex.call(_RECORDS, {"session_id": self.place.session, "block_id": self.place.block, "args": {}},
                                  session_id=self.place.session)
        except RexLayerError as error:
            raise RexActionRefused("pane_unavailable", "scope", "Rex could not read this pane", cause=str(error)) from error
        return owner_from_records(reply)

    @contextmanager
    def session(self) -> Iterator[Session]:
        # `companion` ships with side agents; a pane is named without it.
        from .client import Client
        from .companion.state import Session
        from .companion.storage import Local

        owner = self.owner()
        with Client(owner.state, owner.run) as client:
            yield Session(Local(client, owner.workspace))
