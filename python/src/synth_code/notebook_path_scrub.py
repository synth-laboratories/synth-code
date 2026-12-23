"""Remove this Mac's own paths from text that leaves the notebook."""

from __future__ import annotations

import os
import re
from pathlib import Path

__all__ = ["scrub_machine_paths"]

_MACHINE_PATHS = (
    re.compile(r"file://[^\s\"'<>)\]]+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home|private/var|private|tmp|var/folders|var|etc|Volumes)/[^\s\"'<>)\],;]+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z]:[/\\][^\s\"'<>)\],;]+"),
    re.compile(r"(?<![A-Za-z0-9_])~/[^\s\"'<>)\],;]+"),
)


def scrub_machine_paths(text: str, *, project_root: Path | None = None, private_roots: tuple[Path, ...] = ()) -> str:
    """Remove host home/owner/tmp paths while keeping workspace-relative names readable."""
    if not text:
        return ""
    cleaned = text
    if project_root is not None:
        for variant in sorted({str(project_root), str(project_root.resolve())}, key=len, reverse=True):
            if variant and variant != "/":
                cleaned = cleaned.replace(variant + "/", "./").replace(variant, ".")
    roots = {v for k in ("HOME", "TMPDIR") if (v := os.environ.get(k, "").rstrip("/")) and v != "/"}
    for root in (Path.home(), *private_roots):
        roots.update(c for c in (str(root), str(root.resolve())) if c and c != "/")
    for candidate in sorted(roots, key=len, reverse=True):
        cleaned = cleaned.replace(candidate, "[local-path]")
    for pattern in _MACHINE_PATHS:
        cleaned = pattern.sub("[local-path]", cleaned)
    return cleaned
