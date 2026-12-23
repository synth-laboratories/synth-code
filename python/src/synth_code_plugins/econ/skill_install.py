"""Copy the pack's workflow skills into a folder of the reader's own."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

from .backend.synth_econ_project import EconError, private_write

__all__ = ["install_skills"]


def install_skills(destination: Path) -> dict[str, object]:
    root = files("synth_code_plugins.econ").joinpath("skills")
    sources = sorted(root.iterdir(), key=lambda p: p.name)
    folders = [item for item in sources if item.is_dir() and item.name.startswith("econ-")]
    if len(folders) != 8:
        raise EconError("Installed pack is missing one or more workflow skills")
    contents = {item.name: item.joinpath("SKILL.md").read_bytes() for item in folders}
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in contents.items():
        target = destination / name / "SKILL.md"
        if (
            target.parent.is_symlink()
            or target.is_symlink()
            or (target.exists() and target.read_bytes() != data)
        ):
            raise EconError(f"Skill differs at {target}")
    for name, data in contents.items():
        folder = destination / name
        folder.mkdir(exist_ok=True)
        target = folder / "SKILL.md"
        if not target.exists():
            private_write(target, data)
    return {"skills": sorted(contents), "destination": str(destination)}
