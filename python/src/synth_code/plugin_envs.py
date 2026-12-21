"""Where first-party pack and script environments live (``~/.synth-code/plugins/envs``).

Core owns this path so the script worker, which runs with only Synth Code's own import roots,
resolves it without the plugin SDK; ``synth_code_plugins._sdk.backend_environment`` re-exports it.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ("plugin_envs_root",)


def plugin_envs_root(explicit: Path | None = None) -> Path:
    """Resolve the first-party environment cache without changing user-pack discovery."""
    if explicit is not None:
        return Path(explicit)
    override = os.environ.get("SYNTH_CODE_HOME")
    if override and override.strip():
        home = Path(override).expanduser()
    else:
        home = Path.home() / ".synth-code"
    return home / "plugins" / "envs"
