"""Local author review, installation and clean-profile Try (SUB-1926).

Only the trusted owner CLI can approve an install or local export. Draft
access never supplies an approval. Try operates on verified package bytes
and pinned synthetic data in a disposable, networkless worker.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from ..memory_paths import HOME_ENV
from ..plugin_packages import project_store
from ..plugin_runtime.confined import ConfinedPluginHost
from ..plugin_sdk import (
    ApprovalTier,
    compute_plugin_tree_digest,
    load_plugin_manifest,
)
from ..plugin_sdk.approvals import approves
from ..plugin_sdk.bundle import build_bundle, verify_bundle
from ..plugin_sdk.bundle_models import BundleFormat, PackageProvenance, TrustDecision
from ..plugin_sdk.packaging import PackageManager
from .cookbook import archive_recipe, sample
from .draft_resume import DraftBook, Recipe, Revision, check_context

__all__ = ("inspect_sample", "materialize", "review", "try_archive")


@contextmanager
def materialize(source: dict[str, str], recipe: Recipe, fixture: bytes) -> Iterator[Path]:
    """Only accept files from DraftBook.read, which checks the source allowlist."""
    with tempfile.TemporaryDirectory(prefix="draft-preview-") as scratch:
        folder = Path(scratch).resolve() / recipe.recipe
        for name, text in source.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(text)
        inputs = folder / "tests" / "inputs"
        inputs.mkdir(parents=True)
        (inputs / f"{recipe.tool}.json").write_bytes(fixture)
        yield folder


def inspect_sample(folder: Path, recipe: Recipe, index: int, *, projection: str | None = None) -> dict:
    payload = json.loads(sample(recipe.recipe, index))
    manifest = load_plugin_manifest(folder)
    tool = next((t for t in manifest.tools if t.id == recipe.tool), None)
    if manifest.id != recipe.recipe or tool is None or tool.approval is not ApprovalTier.READ:
        raise ValueError("sample requires a read-only cookbook tool")
    host = ConfinedPluginHost(expected_digest=compute_plugin_tree_digest(folder))
    host.load(folder, approved_grants=manifest.grants.capabilities)
    try:
        output = host.invoke_tool(manifest.id, recipe.tool, payload).output
        display = output
        if projection is not None:
            display = host.project(manifest.id, projection, None, [{"snapshot": output}])
        views = {
            view.id: host.render_view_headless(manifest.id, view.id, display)
            for view in manifest.views
        }
    finally:
        host.unload(manifest.id)
    if any(type(v) is not str or len(v) > 2048 or not v.isprintable() for v in views.values()):
        raise ValueError("unsafe sample text")
    return {"sample": index, "input": payload, "output": output, "views": views}


def _review_packet(
    book: DraftBook, record: Revision, folder: Path, workspace: Path, *, state: Path, export: bool
) -> dict:
    check = book.last_check(record.revision)
    digest = compute_plugin_tree_digest(folder)
    if (
        not check or check["package_digest"] != digest or check["compatible"] is not True
        or check.get("context") != check_context()
    ):
        raise ValueError("check the exact draft in the author sandbox before review")
    manifest = load_plugin_manifest(folder)
    if book.read()[0].revision != record.revision or record.fork:
        raise ValueError("only the current merged revision may be kept")
    plan = PackageManager(project_store(workspace)).preview_install(folder, expected_digest=digest)
    grants = manifest.grants
    named = os.environ.get(HOME_ENV, "").strip()
    profile = Path(named).expanduser() if named else Path.home() / ".synth-code"
    review = {
        "revision": record.revision,
        "draft_project": record.project,
        "owner_profile": hashlib.sha256(
            json.dumps([str(profile.resolve()), str(state)]).encode()
        ).hexdigest(),
        "local_export": export,
        "plugin": plan.plugin_id,
        "version": plan.version,
        "digest": plan.content_digest,
        "previous": plan.previous_digest,
        "executable": plan.executable,
        "capabilities": sorted(c.value for c in grants.capabilities),
        "workspace": grants.workspace_access.value,
        "network": grants.network,
        "compute": grants.compute_mode.value,
        "max_compute_usd": grants.max_compute_usd,
        "max_seeds": grants.max_seeds,
        "max_steps": grants.max_steps,
        "objective_id": record.recipe.objective_id,
        "activation": manifest.activation.value,
        "fixture_digest": record.recipe.fixture_digest,
        "sample_digests": [hashlib.sha256(sample(manifest.id, n)).hexdigest() for n in range(3)],
        "events": [t.event_type for t in manifest.triggers],
        "dependencies": [asdict(dep) for dep in plan.resolved_dependencies],
        "files": sorted(
            path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()
        ),
        "tools": [{"name": tool.id, "approval": tool.approval.value} for tool in manifest.tools],
        "checks": check["verified"],
        "check_context": check["context"],
    }
    # The profile and workspace both matter, even on two machines with the same plugin bytes.
    encoded = json.dumps(review, sort_keys=True, separators=(",", ":")).encode()
    return {**review, "review_digest": hashlib.sha256(encoded).hexdigest()}


def review(
    book: DraftBook,
    record: Revision,
    folder: Path,
    workspace: Path,
    *,
    owner_decision: str | None,
    export: bool,
    state: Path,
) -> dict:
    book.require_editor()
    packet = _review_packet(book, record, folder, workspace, state=state, export=export)
    if owner_decision is None:
        return packet
    if owner_decision != packet["review_digest"]:
        raise PermissionError("stale owner decision")
    store = PackageManager(project_store(workspace))
    if packet["previous"] is not None and packet["previous"] != packet["digest"]:
        raise ValueError("existing installation requires a separate upgrade review")
    manifest = load_plugin_manifest(folder)
    digest = packet["digest"]
    trust = TrustDecision(True, digest, manifest.grants.capabilities, "owner_cli")
    with tempfile.TemporaryDirectory(prefix="reviewed-package-") as scratch:
        archive = Path(scratch) / "plugin.zip"
        provenance = PackageProvenance(
            "local_directory",
            "cookbook://" + manifest.id,
            "local-author",
            datetime.now(UTC).isoformat(),
        )
        build_bundle(folder, archive, bundle_format=BundleFormat.ZIP, provenance=provenance)
        verify_bundle(archive, expected_digest=digest)
        book.require_editor()
        if book.read()[0].revision != record.revision:
            raise ValueError("draft changed since review")
        installed = store.get_installed(manifest.id)
        if installed is None:
            if packet["previous"] is not None:
                raise ValueError("installed package changed during review")
            installed = store.install(archive, trust=trust, expected_digest=digest)
        elif packet["previous"] != installed.content_digest:
            raise ValueError("installed package changed during review")
        if (
            not approves(installed)
            or store.verify_installed(manifest.id).metadata.content_digest != digest
        ):
            raise ValueError("installed package does not match the approval")
        result = {"installed": manifest.id, "digest": digest, "review_digest": owner_decision}
        if export:
            book.require_editor()
            destination = state / f"{manifest.id}-{digest}.zip"
            try:
                with destination.open("xb") as output:
                    os.fchmod(output.fileno(), 0o600)
                    output.write(archive.read_bytes())
            except FileExistsError:
                if (
                    destination.is_symlink()
                    or not destination.is_file()
                    or destination.stat().st_mode & 0o077
                ):
                    raise ValueError("unsafe local export path")
            verify_bundle(destination, expected_digest=digest)
            result["export"] = str(destination)
        return result


def try_archive(path: Path, digest: str, index: int) -> dict:
    """Try never consults or modifies an installed package or an ApprovalBook."""
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("exact reviewed content digest required")
    checked = verify_bundle(path, expected_digest=digest)
    recipe, fixture, projection = archive_recipe(checked)
    expected = f"tests/inputs/{recipe.tool}.json"
    if checked.payload_files.get(expected) != fixture:
        raise ValueError("package has no matching cookbook sample")
    if any(name.startswith("tests/inputs/") and name != expected for name in checked.payload_files):
        raise ValueError("unreviewed sample data")
    with tempfile.TemporaryDirectory(prefix="local-try-") as scratch:
        folder = Path(scratch).resolve() / recipe.recipe
        for name, content in checked.payload_files.items():
            output = folder / name
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as destination:
                destination.write(content)
        if compute_plugin_tree_digest(folder) != digest:
            raise ValueError("package changed before Try")
        result = inspect_sample(folder, recipe, index, projection=projection)
        return {"digest": digest, "installed": False, **result}
