"""Advance a package's projections over the runtime's journal.

The journal is the only source: it is ordered, durable and already holds each event once. A
projection is a pure function of the events before its cursor, computed in the sandbox, so a page
that was applied but not saved is applied again with the same answer. Nothing here runs on a
turn: whoever reads a projection brings it up to date, and a slow package delays that reader only.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend

from ..limits import LIMITS
from ..plugin_runtime.active_packages import Activation, ActivePackages, read_activation, stage_package
from ..plugin_sdk.approvals import approves
from ..plugin_sdk.bundle_models import InstalledPackageRecord
from ..plugin_sdk.contracts import Capability, JsonObject, ProjectionContract
from .contracts import EventCode, EventRefused, JournalEvent, ProjectionState
from .store import load_state, one_writer, save_state

if TYPE_CHECKING:
    from ..client import Client

__all__ = ("Projections",)

_WORKER = "synth_code.plugin_events._worker"

ReadPage = Callable[[int], Sequence[Mapping[str, object]]]
"""The journal's events after a cursor, oldest first; empty at the end."""


class Projections:
    """The projections of the packages a project has turned on, over one session's journal."""

    def __init__(self, workspace: Path, source: str, read_page: ReadPage) -> None:
        self._workspace = workspace.resolve()
        self._source = source
        self._read_page = read_page

    @classmethod
    def of_session(cls, workspace: Path, client: Client) -> Projections:
        def read_page(after: int) -> Sequence[Mapping[str, object]]:
            return client.send("events", after=after, limit=LIMITS.client_event_page_rows)["events"]

        return cls(workspace, client.run, read_page)

    def current(self, package: str, projection: str) -> ProjectionState:
        """The projection after every event in the journal now. Progress is kept page by page."""
        record, declared, activation = self._approved(package, projection)
        # Never hold flock across journal IPC or sandbox execution; serialize only state I/O.
        with one_writer(self._workspace, package, projection):
            try:
                state = load_state(self._workspace, package, record.content_digest, projection, self._source)
            except (OSError, ValueError) as error:
                raise EventRefused(EventCode.STATE_INVALID, package, 0, str(error)) from error
        return self._advance(record, declared, state, None, activation=activation, save=True)

    def rebuilt(self, live: ProjectionState) -> ProjectionState:
        """The same projection computed again from the first event to ``live``'s cursor. Nothing is saved."""
        record, declared, activation = self._approved(live.package, live.projection)
        start = replace(live, revision=record.content_digest, cursor=0, state=None)
        return self._advance(record, declared, start, live.cursor, activation=activation, save=False)

    def _advance(
        self, record: InstalledPackageRecord, declared: ProjectionContract, state: ProjectionState,
        until: int | None, *, activation: Activation, save: bool,
    ) -> ProjectionState:
        def check_authority() -> None:
            if read_activation(self._workspace) != activation:
                # Preserve specific off / grant errors. An identical renewed grant also ends this read.
                self._approved(record.plugin_id, declared.id)
                raise EventRefused(EventCode.PACKAGE_CHANGED, record.plugin_id, state.cursor, "grant changed")

        with TemporaryDirectory(prefix="plugin-events-") as scratch:
            folder = Path(scratch).resolve() / "package"
            staged = False
            while until is None or state.cursor < until:
                check_authority()
                page = self._page(state, until)
                check_authority()
                if not page:
                    return state
                wanted = [event for event in page if event.kind in declared.source_events]
                if wanted and not staged:
                    self._stage(record, folder, state.cursor)
                    staged = True
                    check_authority()
                reduced = self._reduce(record, folder, state, wanted) if wanted else state.state
                check_authority()
                next_state = replace(state, cursor=page[-1].seq, state=reduced)
                if save:
                    with one_writer(self._workspace, record.plugin_id, declared.id):
                        check_authority()
                        try:
                            persisted = load_state(
                                self._workspace, record.plugin_id, record.content_digest, declared.id, self._source
                            )
                        except (OSError, ValueError) as error:
                            raise EventRefused(EventCode.STATE_INVALID, record.plugin_id, state.cursor, str(error)) from error
                        if persisted.cursor >= next_state.cursor:
                            state = persisted
                        else:
                            save_state(self._workspace, next_state)
                            state = next_state
                else:
                    state = next_state
        check_authority()
        return state

    def _page(self, state: ProjectionState, until: int | None) -> list[JournalEvent]:
        """The next events, each exactly one place after the one before."""
        page: list[JournalEvent] = []
        expected = state.cursor + 1
        for raw in self._read_page(state.cursor):
            try:
                event = JournalEvent.decode(raw)
            except (KeyError, ValueError) as error:
                raise EventRefused(EventCode.EVENT_INVALID, state.package, state.cursor, str(error)) from error
            if event.source != self._source or event.seq != expected:
                raise EventRefused(EventCode.GAP, state.package, state.cursor, f"expected {self._source}/{expected}, read {event.id}")
            if until is not None and event.seq > until:
                break
            page.append(event)
            expected += 1
        return page

    def _reduce(
        self, record: InstalledPackageRecord, folder: Path, state: ProjectionState, events: list[JournalEvent]
    ) -> JsonObject:
        try:
            answer = invoke_backend(
                Path(sys.executable), Path(sys.base_prefix), _WORKER, folder.with_name("state"), frozenset(),
                {
                    "package_path": str(folder), "package": record.plugin_id, "revision": record.content_digest,
                    "projection": state.projection, "state": state.state, "events": [event.wire() for event in events],
                },
                timeout=LIMITS.plugin_event_page_seconds, read_paths=(folder,), writable_state=False,
            )
        except BackendRefused as refusal:
            raise EventRefused(
                EventCode.HANDLER_FAILED, record.plugin_id, state.cursor, f"{refusal.code} ({refusal.cause})"
            ) from refusal
        reduced = answer.get("state")
        if not isinstance(reduced, dict):
            raise EventRefused(EventCode.STATE_INVALID, record.plugin_id, state.cursor, "the state is not an object")
        return reduced

    def _approved(self, package: str, projection: str) -> tuple[InstalledPackageRecord, ProjectionContract, Activation]:
        """Read again before each page is saved, so a package that was turned off stops there."""
        activation = read_activation(self._workspace)
        active = None if activation is None else ActivePackages.decode(self._workspace, activation)
        if active is None or package not in active.admission.specs:
            raise EventRefused(EventCode.PACKAGE_OFF, package, 0, "the package is not on")
        record = active.records[package]
        if not approves(record, Capability.EVENT_SUBSCRIBE):
            raise EventRefused(EventCode.NOT_GRANTED, package, 0, "event_subscribe was not approved")
        for declared in active.manifests[package].projections:
            if declared.id == projection:
                assert activation is not None
                return record, declared, activation
        raise EventRefused(EventCode.PROJECTION_UNKNOWN, package, 0, projection)

    def _stage(self, record: InstalledPackageRecord, folder: Path, cursor: int) -> None:
        try:
            stage_package(self._workspace, record, folder, {})
        except (OSError, ValueError) as error:
            raise EventRefused(EventCode.PACKAGE_CHANGED, record.plugin_id, cursor, type(error).__name__) from error
