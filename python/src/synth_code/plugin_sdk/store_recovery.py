"""Finish or take back an update of a package that was interrupted.

The note about it lies in the project's store, so somebody else may have written it. It says which
package and version it was about. The folders follow from that (`store_layout`); a note that names
other folders is refused, left where it is and reported.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from .. import project_file
from ..companion.storage import decode
from .bundle_models import InstalledPackageRecord, PackageError, PackageErrorCode
from .store_layout import StoreLayout

__all__ = ("JOURNALS_MAX", "Interrupted", "UpdatePhase", "read_interrupted")

JOURNALS_MAX: Final = 32


class UpdatePhase(StrEnum):
    STAGING = "staging"
    SWITCHING = "switching"
    COMMITTED = "committed"


@dataclass(frozen=True, slots=True)
class Interrupted:
    tx_id: str
    plugin_id: str
    phase: UpdatePhase
    previous: InstalledPackageRecord | None
    stage: Path
    target: Path
    journal: Path


def read_interrupted(layout: StoreLayout, journal: Path, *, limit: int) -> Interrupted:
    """Decode one note, or refuse it by name."""
    try:
        raw = project_file.read(layout.root, journal.relative_to(layout.root), limit=limit)
        if raw is None:
            raise ValueError("the note is gone")
        note = decode(raw)
        tx_id, plugin_id, phase = str(note["tx_id"]), str(note["plugin_id"]), UpdatePhase(note["phase"])
        previous = note.get("previous")
        named = {name: Path(str(note[name])) for name in ("stage_dir", "target_dir")}
        # A note of 0.0.6 has the candidate as well; one without it named no version to remove.
        version, digest = str(note["candidate_version"]), str(note["candidate_digest"])
    except (KeyError, ValueError, OSError) as error:
        raise PackageError(
            PackageErrorCode.RECOVERY_FAILED, journal.name, f"the note about an interrupted update cannot be read: {error}"
        ) from error
    stage, target = layout.stage(tx_id), layout.version(plugin_id, version, digest)
    if layout.journal(tx_id) != journal:
        raise PackageError(PackageErrorCode.UNSAFE_PATH, journal.name, "the note is filed under another name")
    for name, folder in (("stage_dir", stage), ("target_dir", target)):
        own = folder.relative_to(layout.root).parts
        if named[name].parts[-len(own):] != own:
            raise PackageError(PackageErrorCode.UNSAFE_PATH, journal.name, "the note names a folder that is not the store's own")
    return Interrupted(
        tx_id, plugin_id, phase, None if previous is None else layout.record(plugin_id, previous), stage, target, journal
    )
