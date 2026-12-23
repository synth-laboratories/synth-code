"""Which Python an executable is, asked of the executable itself."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from .limits import LIMITS

__all__ = ("probe_python_version",)

_VERSION_RE = re.compile(r"(?:Python\s+)?(\d+)\.(\d+)")


def probe_python_version(executable: Path) -> tuple[int, int] | None:
    """Return ``(major, minor)`` for an already-validated Python executable."""
    resolved = executable.resolve()
    if resolved == Path(sys.executable).resolve():
        return (sys.version_info.major, sys.version_info.minor)
    try:
        completed = subprocess.run([str(resolved), "-I", "-S", "-B", "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"], cwd=resolved.parent, env={"LANG": "en_US.UTF-8"}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LIMITS.notebook_tool_version_seconds, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    match = _VERSION_RE.search(completed.stdout.strip() or completed.stderr.strip()) if completed.returncode == 0 else None
    return (int(match.group(1)), int(match.group(2))) if match else None
