"""What this person approved for each project's packages, kept with their own settings.

Actor: a folder that was opened. Operation: run a package's code, or add its roles and text to the
agent. Resource: the agent and the conversation. Authority: this person's approval of these exact
bytes for this folder.

A project's store says which packages it has. Whoever made the folder wrote that store, so nothing
in it counts as an approval: only an entry here does. A store that 0.0.6 made keeps its approvals in
the project. Its packages stay installed, and each one is asked about once more.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Self, TypeAlias

from ..companion.storage import canonical, decode, exclusive, read
from ..companion.storage import replace as replace_file
from ..memory_paths import HOME_ENV
from .bundle_models import InstalledPackageRecord, TrustDecision
from .contracts import Capability
from .core_authority import core_authority

__all__ = ("EARLIER_APPROVAL_WORDS", "NOT_APPROVED_WORDS", "ApprovalBook", "StoreApprovals", "approves")

NOT_APPROVED_WORDS: Final = "Not approved here"
EARLIER_APPROVAL_WORDS: Final = "Earlier one not carried over"
_SCHEMA: Final = 1
_FOLDER: Final = "plugin-approvals"
_Packages: TypeAlias = dict[str, dict[str, dict[str, Any]]]


def approves(record: InstalledPackageRecord, *needed: Capability) -> bool:
    """Whether this person approved these bytes here, with every capability in ``needed``.

    ``record`` comes from a store that applied the :class:`ApprovalBook`.
    """
    trust = record.trust_decision
    return (
        trust is not None
        and trust.approved
        and hmac.compare_digest(trust.expected_digest, record.content_digest)
        and all(item in record.approved_grants and item in trust.approved_capabilities for item in needed)
    )


@dataclass(frozen=True, slots=True)
class StoreApprovals:
    """The approvals for one project's store, as read once."""

    packages: Mapping[str, Mapping[str, tuple[TrustDecision, frozenset[Capability]]]]

    def applied(self, record: InstalledPackageRecord) -> InstalledPackageRecord:
        """RECORD with the approval that stands here, whatever the project's file says about one."""
        trust, grants = self.packages.get(record.plugin_id, {}).get(record.content_digest, (None, frozenset()))
        if trust is None or not trust.approved:
            grants = frozenset()
        named = record.trust_decision
        earlier = trust is None and named is not None and named.approved
        return replace(record, trust_decision=trust, approved_grants=grants, earlier_approval=earlier)


class ApprovalBook:
    """One private file for each project's store, named after the store's real path."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    @classmethod
    def of_person(cls) -> Self:
        named = os.environ.get(HOME_ENV, "").strip()
        home = Path(named).expanduser() if named else Path.home() / ".synth-code"
        return cls(home / _FOLDER)

    def raw(self, store: Path) -> bytes | None:
        """The exact bytes a decision is made from; asked for again before a package runs."""
        return read(self._path(store))

    def incarnation(self, store: Path) -> tuple[int, int, int] | None:
        """Detect replacement even when withdrawal and reapproval restore identical bytes."""
        try:
            info = self._path(store).lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_ctime_ns

    def capture(self, store: Path) -> tuple[bytes | None, tuple[int, int, int] | None]:
        """Refuse a withdrawal or replacement in the middle of reading an approval."""
        store = store.resolve()
        before = self.incarnation(store)
        raw = self.raw(store)
        if self.incarnation(store) != before or (before is None) != (raw is None):
            raise ValueError("plugin approval changed while reading")
        return raw, before

    def of(self, store: Path, raw: bytes | None) -> StoreApprovals:
        return StoreApprovals(MappingProxyType({
            plugin_id: MappingProxyType({
                digest: (TrustDecision.from_dict(entry["trust"]), frozenset(Capability(item) for item in entry["grants"]))
                for digest, entry in revisions.items()
            })
            for plugin_id, revisions in _packages(store, raw).items()
        }))

    def core_revisions(self, store: Path, raw: bytes | None, authority: str) -> set[tuple[str, str]]:
        """The package must also pass normal trust and capability checks before use."""
        return {
            (plugin, revision)
            for plugin, revisions in _packages(store, raw).items()
            for revision, entry in revisions.items()
            if entry.get("core_authority", "") == authority
        }

    def approve(self, store: Path, record: InstalledPackageRecord, trust: TrustDecision) -> None:
        """Keep TRUST for the bytes of RECORD. The approval of an earlier version stays, for undo."""
        entry = {"trust": trust.to_dict(), "grants": sorted(item.value for item in record.approved_grants)}
        if record.approved_grants <= {Capability.WORKSPACE_READ}:
            entry["core_authority"] = core_authority(store)
        self._change(store, lambda packages: packages.setdefault(record.plugin_id, {}).__setitem__(record.content_digest, entry))

    def withdraw(self, store: Path, record: InstalledPackageRecord, trust: TrustDecision) -> None:
        """Withdraw all earlier revisions atomically, keeping the active refusal visible."""
        if trust.approved or trust.approved_capabilities or trust.expected_digest != record.content_digest:
            raise ValueError("withdrawal must refuse the installed revision")
        refusal = {record.content_digest: {"trust": trust.to_dict(), "grants": []}}
        self._change(store, lambda packages: packages.__setitem__(record.plugin_id, refusal))

    def forget(self, store: Path, plugin_id: str) -> None:
        self._change(store, lambda packages: packages.pop(plugin_id, None))

    def _path(self, store: Path) -> Path:
        return self._folder / f"{hashlib.sha256(os.fsencode(store.resolve())).hexdigest()}.json"

    def _change(self, store: Path, change: Callable[[_Packages], object]) -> None:
        store = store.resolve()
        path = self._path(store)
        with exclusive(self._folder, path.stem):
            before = read(path)
            packages = _packages(store, before)
            change(packages)
            after = canonical({"schema": _SCHEMA, "store": str(store), "packages": packages}) if packages else None
            replace_file(path, before, after)


def _packages(store: Path, raw: bytes | None) -> _Packages:
    if raw is None:
        return {}
    data = decode(raw)
    if data.get("schema") != _SCHEMA or data.get("store") != str(store.resolve()) or not isinstance(data.get("packages"), dict):
        raise ValueError("the plugin approvals of this folder were written by another version")
    return data["packages"]
