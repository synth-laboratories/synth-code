"""A notebook's own store, which no agent's command opens.

Actor: a command an agent asked for, or Advisor's own process. Operation: read, list, change or
rename. Resource: ``.synth-notebook`` and ``.synth-evidence``, in this project and in any other one.
Authority: none here. An agent gets the pages that a person shared, through Agent access, and those
only; a command with ``writes=[]`` runs without a card, so the store cannot depend on an approval.

macOS closes the names everywhere. Bubblewrap binds paths, not names, so Linux closes what
:func:`synth_code.bubblewrap.hidden` finds in the workspace, and outside it what
:func:`synth_code.known_notebooks.known_stores` has a record of or the command names.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Final

__all__ = ("STORES", "bubblewrap_masks", "is_store", "seatbelt_rules")

STORES: Final = (".synth-notebook", ".synth-evidence")


def is_store(name: str) -> bool:
    """True for a store's folder name. Letter case is ignored, as the default macOS volume does."""
    return name.lower() in STORES


def _named(name: str) -> str:
    return "".join(f"[{ch}{ch.upper()}]" if ch.isalpha() else "[.]" if ch == "." else ch for ch in name)


def seatbelt_rules(folders: Iterable[str] = ()) -> str:
    """Close every store, and the folders that the parameters FOLDERS name. Its own name stays visible, so ``ls -la`` and ``git status`` still work.

    Place this last: an approved write to the whole project opens no store.
    """
    names = "|".join(map(_named, STORES))
    return (f'(deny file-read* (regex #"/({names})/"))\n'
            f'(deny file-read-data file-read-xattr file-write* (regex #"/({names})(/|$)"))\n'
            + "".join(f'(deny file-read-data file-read-xattr file-write* (subpath (param "{name}")))\n' for name in folders))


def bubblewrap_masks(folders: Iterable[Path]) -> list[str]:
    """Bubblewrap arguments that show an empty folder in place of each store."""
    return [part for folder in dict.fromkeys(folders) for part in ("--tmpfs", os.fspath(folder))]
