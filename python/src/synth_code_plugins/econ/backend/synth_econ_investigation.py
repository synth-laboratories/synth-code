"""Start a private investigation from an opened public package.

The project gets the question and the approved model and statement. It never inherits a review,
and it gets the published proof only when asked. The package stays as it was opened.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from .synth_econ_package import PackageIntegrityError
from .synth_econ_project import MAX_ARTIFACT, EconError, Project
from .synth_econ_replay import SOLUTION, TARGET
from .synth_econ_reproduce import PinnedPublicWorkspace

__all__ = ["start_investigation"]

# The first of these that a package has states its question in full. The title always names it.
_QUESTION_FILES = ("question.md", "problem.md", "README.md")
_ROLE_FILES = {
    "model": "lean/Model.lean",
    "target": f"lean/{TARGET}",
    "environment": "lean/environment.json",
}
_QUESTION_CHARACTERS = 512


def _inputs(workspace: PinnedPublicWorkspace, *, with_proof: bool) -> dict[str, bytes]:
    artifacts = workspace.package.artifacts
    wanted = _ROLE_FILES | ({"solution": f"lean/{SOLUTION}"} if with_proof else {})
    if with_proof and wanted["solution"] not in artifacts:
        raise PackageIntegrityError("The package has no proof to start from")
    found = {role: artifacts[name] for role, name in wanted.items() if name in artifacts}
    if (name := next((name for name in _QUESTION_FILES if name in artifacts), None)) is not None:
        found["source"] = artifacts[name]
    if too_long := sorted(role for role, data in found.items() if len(data) > MAX_ARTIFACT):
        raise EconError(f"Package files are too long for a project: {', '.join(too_long)}")
    return found


def start_investigation(
    workspace: PinnedPublicWorkspace, folder: Path, *, key: str, actor: str, with_proof: bool
) -> Project:
    """Create ``folder``. Everything that can be refused is refused before that."""
    workspace.verify_original_unchanged()
    if folder.exists() or folder.is_symlink():
        raise EconError("An investigation needs a new folder")
    if folder.resolve().is_relative_to(workspace.root.resolve()):
        raise EconError("Keep the investigation outside the opened package")
    inputs = _inputs(workspace, with_proof=with_proof)
    package = workspace.package
    origin = {
        "manifest_sha256": workspace.manifest_sha256,
        "problem": package.problem_id,
        "version": package.version,
        "layout": str(package.layout),
        "proof": "included" if with_proof else "left_out",
    }
    contributor = f"package-{workspace.manifest_sha256[:12]}"
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".econ-start-") as staging:
        staged = Path(staging) / "project"
        question = package.title[:_QUESTION_CHARACTERS]
        project = Project.create(staged, key, question, actor, origin=origin)
        for role, data in sorted(inputs.items()):
            project.put_bytes(role, data, contributor)
        staged.rename(folder)
    return Project(folder)
