"""Where first-party pack and script environments live (``~/.synth-code/plugins/envs``).

Core owns this path so the script worker, which runs with only Synth Code's own import roots,
resolves it without the plugin SDK; ``synth_code_plugins._sdk.backend_environment`` re-exports it.
"""

from __future__ import annotations

from pathlib import Path

from .synth_home import synth_home

__all__ = ("packages_left_behind", "plugin_envs_root", "plugins_root")


def plugins_root() -> Path:
    return synth_home() / "plugins"


def packages_left_behind() -> bool:
    """Whether packages of an older version lie in the usual home while this login's home is elsewhere."""
    usual = Path.home() / ".synth-code" / "plugins" / "user"
    return usual != plugins_root() / "user" and usual.is_dir() and any(usual.iterdir())


def plugin_envs_root(explicit: Path | None = None) -> Path:
    """Where the environments of first-party packs are kept, or the folder a caller names."""
    if explicit is not None:
        return Path(explicit)
    return plugins_root() / "envs"
