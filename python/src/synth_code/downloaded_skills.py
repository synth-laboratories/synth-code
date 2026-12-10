"""Owner-installed skill bodies and their retained Synth release pins."""

from __future__ import annotations

from . import downloaded_extensions, downloaded_packs
from .extension_downloads import DownloadRefused, validate_name

__all__ = ("download", "names", "read")


def _validate_guide(name: str, content: str) -> None:
    from .skills import guide_audience, guide_field

    if guide_field(content, "name") != name or guide_audience(content) not in {
        "agent",
        "operator",
    }:
        raise DownloadRefused(
            "skill_manifest_invalid",
            "Downloaded skill must declare its name and audience",
        )


def names() -> tuple[str, ...]:
    return downloaded_extensions.names("skill")


def read(name: str) -> str:
    content = downloaded_extensions.read("skill", name)
    _validate_guide(name, content)
    return content


def download(name: str, commit: str, sha256: str, *, offline: bool) -> dict[str, str]:
    from .skills import FEATURE_SKILLS, bundled_skills

    validate_name(name)
    if (
        name in FEATURE_SKILLS
        or name in bundled_skills()
        or name in downloaded_packs.CATALOG
    ):
        raise DownloadRefused(
            "skill_already_bundled", f"Skill {name} ships in this installation"
        )
    return downloaded_extensions.download(
        "skill",
        name,
        commit,
        sha256,
        source_path=f"extensions/skills/{name}/SKILL.md",
        validate=_validate_guide,
        offline=offline,
    )
