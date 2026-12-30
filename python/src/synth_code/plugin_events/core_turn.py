"""Owner-selected Core subscription for a journal and run. See SUB-1959."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from ..client import Client
from ..memory_paths import memory_home
from ..owner_file import exclusive, replace
from ..plain_file import canonical, decode, read
from ..plugin_sdk import EventAction, EventCatalog, EventContract, EventDenied, EventLedger, EventScope
from ..plugin_sdk._event_ledger import channel
from ..plugin_sdk.core_authority import core_authority
from ..plugin_sdk.event_catalog import digest, encode
from ..provider_runtime_hooks import NextTurnInput
from .mounted import MountedRoute, ProjectionReader, _format_next_turn_block, _private_file
from .saved import _stamp

__all__ = ("collect_turn", "mount")


def _path(workspace: Path, journal: str, run: str) -> Path:
    key = digest([str(workspace.resolve()), journal, run])
    return memory_home().root.parent / "core-events" / f"{key}.json"


def _journal(path: Path, workspace: Path, run: str, turn: str | None) -> tuple[str, int]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        journal = db.execute("SELECT journal FROM step_namespace WHERE id=1").fetchone()
        if not journal or db.execute("SELECT target FROM binding WHERE id=1").fetchone() != (str(workspace.resolve()),):
            raise EventDenied("wrong_project")
        if turn is None:
            # A new mount cannot change a step that the runtime already requested.
            row = db.execute("SELECT coalesce(max(requested_seq),0) FROM turn_steps WHERE run=?", (run,)).fetchone()
        else:
            row = db.execute(
                "SELECT requested_seq FROM turn_steps WHERE run=? AND turn=? AND step=0 AND state='requested'",
                (run, turn),
            ).fetchone()
        if not row or type(row[0]) is not int:
            raise EventDenied("unknown_turn")
        return journal[0], row[0]


def _owner(route: MountedRoute, ledger: EventLedger, journal: Path) -> str:
    account = core_authority(route.workspace / ".synth/plugins")
    record, _, activation = route._resolve()
    auth = ledger._authority(route.scope, "subscribe", "read", "next_turn")
    if account is None or auth["paused"] or "core" not in json.loads(auth["roles"]):
        raise EventDenied("inactive_core_route")
    contract = ledger.catalog.resolve(route.name, route.version)
    arguments = {"resource": route.scope.resource}
    ledger.cursor(route.scope, contract, arguments)
    if not ledger.db.execute(
        """SELECT 1 FROM routes WHERE scope=? AND generation=? AND channel=? AND target='core'
           AND action='next_turn' AND rule=? AND pin=? AND cost=0""",
        (
            route.scope.key,
            route.scope.generation,
            channel(contract, arguments),
            route._rule(record.content_digest),
            contract.fingerprint,
        ),
    ).fetchone():
        raise EventDenied("not_enrolled")
    info = journal.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise EventDenied("unsafe_journal")
    return digest([account, _stamp(activation), auth["selection"], info.st_dev, info.st_ino])


def mount(client: Client, route: MountedRoute, ledger: EventLedger) -> None:
    """Remember one explicitly selected subscription in private owner storage."""
    journal = client.state.resolve() / "journal.sqlite"
    namespace, sequence = _journal(journal, route.workspace, client.run, None)
    path = _path(route.workspace, namespace, client.run)
    reader = ProjectionReader.capture(ledger)
    contract = ledger.catalog.resolve(route.name, route.version)
    choice = {
        "owner": _owner(route, ledger, journal),
        "journal": str(journal),
        "through": sequence,
        "ledger": str(reader.path),
        "identity": reader.identity,
        "package": route.package,
        "handler": route.handler,
        "scope": asdict(route.scope),
        "contract": {
            "name": contract.name,
            "version": contract.version,
            "arguments": contract.arguments,
            "payload": contract.payload,
            "delivery": contract.delivery,
            "audiences": sorted(contract.audiences),
        },
    }
    with exclusive(path.parent, path.stem):
        if path.parent.lstat().st_mode & 0o077:
            raise EventDenied("private_storage_required")
        replace(path, read(path), canonical(choice))


def collect_turn(workspace: Path, identity: str) -> NextTurnInput:
    """An unavailable or withdrawn mount leaves the ordinary model request intact."""
    empty = NextTurnInput((), "")
    namespace, run, turn = identity.split("/")
    path = _path(workspace, namespace, run)
    try:
        if not path.is_file() or path.parent.lstat().st_mode & 0o077:
            return empty
        with exclusive(path.parent, path.stem):
            _private_file(path)
            raw = read(path)
            if raw is None:
                return empty
            choice = decode(raw)
            journal = Path(choice["journal"])
            actual, sequence = _journal(journal, workspace, run, turn)
            scope = EventScope(**choice["scope"])
            if actual != namespace or scope.session != run or sequence <= choice["through"]:
                return empty
            # Reserve even an empty step before claiming. A lost reply cannot drain the next batch.
            choice["through"] = sequence
            reserved = canonical(choice)
            replace(path, raw, reserved)
            spec = choice["contract"]
            spec.update(delivery=tuple(spec["delivery"]), audiences=frozenset(spec["audiences"]))
            contract = EventContract(**spec)
            route = MountedRoute(
                workspace,
                scope,
                choice["package"],
                choice["handler"],
                contract.name,
                contract.version,
                role="core",
                delivery_action=EventAction.NEXT_TURN,
            )
            source = Path(choice["ledger"])
            if not source.is_absolute() or _private_file(source) != tuple(choice["identity"]):
                return empty
            with closing(EventLedger(source, EventCatalog(contract))) as ledger:

                def check() -> None:
                    if (
                        read(path) != reserved
                        or _private_file(source) != tuple(choice["identity"])
                        or _owner(route, ledger, journal) != choice["owner"]
                        or _journal(journal, workspace, run, turn) != (namespace, sequence)
                    ):
                        raise EventDenied("session_changed")

                check()
                operations = route.bind_core_turn(ledger, journal=namespace, turn=turn)(identity)
                blocks = []
                for operation in operations:
                    check()
                    message = ledger.read(scope, operation)
                    blocks.append(
                        _format_next_turn_block(
                            message["name"],
                            message["version"],
                            message["revision"],
                            message["event"],
                            encode(message["data"]),
                        )
                    )
                check()
                return NextTurnInput(operations, "\n".join(blocks))
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        return empty
