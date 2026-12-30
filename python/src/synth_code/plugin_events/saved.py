"""One owner-selected projection per thread. Project files never name a ledger or decide an account."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from ..owner_file import exclusive, replace
from ..plain_file import canonical, decode, read
from ..plugin_runtime.active_packages import Activation, read_activation
from ..plugin_sdk import EventCatalog, EventContract, EventDenied, EventLedger, EventLifetime, EventScope
from ..plugin_sdk.core_authority import core_authority
from ..plugin_sdk.event_catalog import digest
from .mounted import MountedRoute, _private_file

if TYPE_CHECKING:
    from ..client import Client
    from ..plugin_panels import _Mount

__all__ = ("ProjectionFault", "accept", "choose", "current", "forget", "last_fault")

_MAX_FAULTS = 64
_FAULT_LOCK = Lock()
_FAULTS: dict[Path, ProjectionFault] = {}


@dataclass(frozen=True, slots=True)
class ProjectionFault:
    """Explicit degraded/fault state recorded when a saved projection cannot be resolved."""

    key: tuple[str, str] | None
    code: str
    detail: str


def _record_fault(path: Path, key: tuple[str, str] | None, code: str, detail: str) -> None:
    resolved = path.resolve(strict=False)
    with _FAULT_LOCK:
        if resolved not in _FAULTS and len(_FAULTS) >= _MAX_FAULTS:
            _FAULTS.pop(next(iter(_FAULTS)))
        _FAULTS[resolved] = ProjectionFault(key=key, code=code, detail=detail)


def _clear_fault(path: Path) -> None:
    resolved = path.resolve(strict=False)
    with _FAULT_LOCK:
        _FAULTS.pop(resolved, None)


def last_fault(path: Path) -> ProjectionFault | None:
    """Return the most recent degraded/fault state for a saved projection path, if any."""
    resolved = path.resolve(strict=False)
    with _FAULT_LOCK:
        return _FAULTS.get(resolved)


def _stamp(activation: Activation) -> str:
    hashes = [
        hashlib.sha256(raw).hexdigest() for raw in (activation.store, activation.config, activation.approvals or b"")
    ]
    return digest([hashes, activation.incarnation, activation.approval_incarnation])


def _owner(client: Client, workspace: Path, activation: Activation, expected: _Mount | None = None) -> str:
    status = client.companion("status")
    if client.viewer is not None or not (
        status.get("status") == "unbound"
        or (status.get("status") == "active" and status.get("run") == client.run and status.get("generation"))
    ):
        raise EventDenied("unavailable_panel_owner")
    account = core_authority(workspace / ".synth/plugins")
    if account is None:
        raise EventDenied("unavailable_panel_owner")
    journal = client.state.resolve() / "journal.sqlite"
    info = journal.lstat()
    if expected is not None and (
        expected.authority != account or expected.owner != status or expected.identity != (info.st_dev, info.st_ino)
    ):
        raise EventDenied("panel_owner_changed")
    if not stat.S_ISREG(info.st_mode):
        raise EventDenied("wrong_panel_session")
    return digest(
        ["v1", str(journal), info.st_dev, info.st_ino, client.run, str(workspace), account, status, _stamp(activation)]
    )


def choose(path: Path, mount: _Mount) -> str:
    """Persist an owner's explicit display preference only. Never create a subscription."""
    client, route, reader = mount.client, mount.route, mount.reader
    activation = mount.activation
    ledger = reader.ledger
    owner = _owner(client, route.workspace, activation, mount)
    record, _, _ = route._resolve()
    route.check_projection(ledger, record.content_digest)
    contract = ledger.catalog.resolve(route.name, route.version)
    choice = {
        "owner": owner,
        "view": mount.view,
        "package": route.package,
        "handler": route.handler,
        "scope": asdict(route.scope),
        "ledger": str(reader.path),
        "identity": reader.identity,
        "contract": {
            "name": contract.name,
            "version": contract.version,
            "arguments": contract.arguments,
            "payload": contract.payload,
            "lifetime": contract.lifetime,
            "delivery": contract.delivery,
            "audiences": sorted(contract.audiences),
            "projection_only": contract.projection_only,
        },
    }
    with exclusive(path.parent, path.stem):
        if path.parent.lstat().st_mode & 0o077:
            raise EventDenied("private_storage_required")
        before = read(path)
        if before is not None:
            _private_file(path)
        if read_activation(route.workspace) != activation or owner != _owner(
            client, route.workspace, activation, mount
        ):
            raise EventDenied("activation_changed")
        raw = canonical(choice)
        replace(path, before, raw)
        return hashlib.sha256(raw).hexdigest()


def accept(
    path: Path, client: Client, workspace: Path, activation: Activation,
    key: tuple[str, str], revision: str, offer: str, show: Callable[[], object],
) -> None:
    """Promote only the exact host offer this owner selected, never a CLI-supplied route."""
    pending = path.with_suffix(".offer")
    with exclusive(path.parent, path.stem):
        raw = read(pending)
        if raw is None or hashlib.sha256(raw).hexdigest() != offer:
            raise EventDenied("unknown_panel_offer")
        before = read(path)
        if before is not None:
            _private_file(path)
        try:
            projection = current(pending, client, workspace, activation, {key: revision}, accepting=True)
        except EventDenied as exc:
            if str(exc) not in {"revoked_or_stale", "projection_unavailable"}:
                raise
            raise EventDenied("stale_panel_offer") from exc
        if projection is None:
            raise EventDenied("stale_panel_offer")
        if read(pending) != raw:
            raise EventDenied("stale_panel_offer")
        replace(path, before, raw)
        try:
            show()
        except BaseException:
            replace(path, raw, before)
            raise


def forget(path: Path) -> None:
    _clear_fault(path)
    with exclusive(path.parent, path.stem):
        replace(path, read(path), None)


def current(
    path: Path, client: Client, workspace: Path, activation: Activation, visible: dict[tuple[str, str], str],
    *, accepting: bool = False,
) -> tuple[tuple[str, str], dict] | None:
    """Resolve a previously named, visible panel. Never touch an event file for a closed view.

    Never returns an active empty projection ``(key, {})`` on denial or storage fault:
    - Storage/SQLite errors (``OSError``, ``sqlite3.Error``) record a fault and propagate.
    - ``EventDenied`` propagates when ``accepting=True`` and records a degraded fault + returns
      ``None`` (inactive) during panel refreshes.
    - Stale owner, session, or ledger identity records a fault and returns ``None``.
    """
    key: tuple[str, str] | None = None
    try:
        try:
            folder = path.parent.lstat()
        except FileNotFoundError:
            _clear_fault(path)
            return None
        if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o077:
            _record_fault(path, None, "private_storage_required", "choice folder is not private")
            return None
        try:
            _private_file(path)
            raw = read(path)
        except FileNotFoundError:
            _clear_fault(path)
            return None
        if raw is None:
            _clear_fault(path)
            return None
        choice = decode(raw)
        key = choice["package"], choice["view"]
        if key not in visible:
            return None
        if choice["owner"] != _owner(client, workspace, activation):
            _record_fault(path, key, "owner_mismatch", "saved projection owner changed")
            return None
        scope = EventScope(**choice["scope"])
        if scope.session != client.run:
            _record_fault(path, key, "session_mismatch", "saved projection session differs")
            return None
        spec = choice["contract"]
        spec.update(
            lifetime=EventLifetime(spec["lifetime"]),
            delivery=tuple(spec["delivery"]),
            audiences=frozenset(spec["audiences"]),
        )
        contract = EventContract(**spec)
        route = MountedRoute(workspace, scope, key[0], choice["handler"], contract.name, contract.version)
        ledger = Path(choice["ledger"])
        identity = tuple(choice["identity"])
        if not ledger.is_absolute() or identity != _private_file(ledger):
            _record_fault(path, key, "ledger_identity_mismatch", "ledger path or file identity changed")
            return None
        with closing(EventLedger.read_only(ledger, EventCatalog(contract))) as reader:
            if identity != _private_file(ledger):
                _record_fault(path, key, "ledger_identity_mismatch", "ledger identity changed during read")
                return None
            route.check_projection(reader, visible[key])
            value = route.current(reader, visible[key])
            if (
                read_activation(workspace) == activation
                and read(path) == raw
                and choice["owner"] == _owner(client, workspace, activation)
                and identity == _private_file(ledger)
            ):
                confirmed = route.confirm_projection(reader, visible[key], value, accepting=accepting)
                if confirmed is None:
                    if value is None and not reader._authority(scope, "read", "subscribe")["paused"]:
                        _clear_fault(path)
                        return key, {}
                    _record_fault(path, key, "projection_unconfirmed", "projection is paused or unconfirmed")
                    return None
                _clear_fault(path)
                return key, confirmed
        _record_fault(path, key, "activation_changed", "activation or owner changed during read")
        return None
    except EventDenied as exc:
        _record_fault(path, key, str(exc) or "event_denied", str(exc))
        if accepting:
            raise
        return None
    except (OSError, sqlite3.Error) as exc:
        _record_fault(path, key, type(exc).__name__, str(exc))
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        _record_fault(path, key, type(exc).__name__, str(exc))
        if accepting:
            raise EventDenied("invalid_panel_choice") from exc
        return None
