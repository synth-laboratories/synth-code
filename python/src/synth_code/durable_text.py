"""Publish complete local records with a file and directory durability barrier."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

__all__ = ("replace_text",)


def replace_text(path: Path, text: str) -> None:
    """Return only after the new file and its name have reached the filesystem."""
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".pending-", delete=False
        ) as pending:
            staged = Path(pending.name)
            pending.write(text)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
