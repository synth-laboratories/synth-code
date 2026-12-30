#!/usr/bin/env python3
"""Create the canonical publish manifest from verified wheels and a public Git checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
import tomllib
from pathlib import Path

if __package__:
    from . import verify_publish as verifier
else:
    import verify_publish as verifier


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", str(repo), *args], text=True, timeout=15,
    ).strip()


def create(assets: Path, public_source: Path, public_commit: str, runtimes: dict[str, Path], *, qualification: Path | None = None) -> dict:
    """Bind the wheels to the clean public source and independently fetched runtimes."""
    verifier.require(not assets.resolve().is_relative_to(public_source.resolve()), "Assets must stay outside public source")
    head, tree = git(public_source, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    verifier.require(head == public_commit, "Public checkout differs from the pinned commit")
    verifier.require(not git(public_source, "status", "--porcelain"), "Public checkout contains changes")
    project = tomllib.loads(git(public_source, "show", f"{head}:{verifier.EXPORT_PYPROJECT}")).get("project")
    verifier.require(isinstance(project, dict), "Public source is missing the project table")
    verifier.require(project.get("name") == verifier.PROJECT, "Public source project name differs from release")
    declared_version = project.get("version")
    verifier.require(isinstance(declared_version, str), "Public source is missing a string project version")
    version = verifier.release_version(declared_version, verifier.Channel.STABLE)
    verifier.require(runtimes.keys() == set(verifier.RELEASE_PLATFORMS.values()), "Runtime platform set differs from release")

    wheels = []
    for platform, native_platform in sorted(verifier.RELEASE_PLATFORMS.items()):
        filename = verifier.wheel_filename(platform, version)
        wheels.append({
            "filename": filename,
            "native_platform": native_platform,
            "native_sha256": verifier.sha(verifier.bounded_file(runtimes[native_platform], verifier.MAX_BYTES)),
            "platform": platform,
            "sha256": verifier.sha(verifier.bounded_file(assets / filename, verifier.MAX_BYTES)),
            "source_commit": head,
        })
    manifest = {
        "schema": verifier.SCHEMA,
        "project": verifier.PROJECT,
        "version": version,
        "repository": verifier.REPOSITORY,
        "public_commit": head,
        "public_tree": tree,
        "wheels": wheels,
    }
    if verifier.requires_qualification(version):
        candidate = verifier.candidate_digest(manifest)
        verifier.require(qualification is not None, f"Missing --qualification directory for {candidate}")
        receipts = {}
        for lane in sorted(verifier.REQUIRED_CHECKS):
            report = verifier.bounded_file(qualification / f"{lane}.json", 4 * 1024 * 1024)
            data = json.loads(report)
            verifier.require(isinstance(data, dict) and data.get("lane") == lane
                             and data.get("candidate_sha256") == candidate,
                             f"{lane}: wrong lane or candidate")
            cases = data.get("cases")
            verifier.require(isinstance(cases, dict) and verifier.REQUIRED_CHECKS[lane] <= cases.keys() and all(
                name.strip() and result == "pass" for name, result in cases.items()
            ), f"{lane}: failed, empty or skipped checks")
            receipts[lane] = {
                "candidate_sha256": candidate, "completed_at": data.get("completed_at"),
                "checks": sorted(verifier.REQUIRED_CHECKS[lane]),
                "report_sha256": verifier.sha(report), "passed": len(cases), "failed": 0, "skipped": 0,
            }
        manifest["qualification"] = receipts
    raw = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    verifier.verify_assets(assets, raw, export_tree=public_source, version=version)
    verifier.verify_checked_out(public_source, manifest)
    # Link the verified document into place without overwriting an existing manifest.
    destination = assets / "publish-manifest.json"
    with tempfile.TemporaryDirectory(prefix="manifest-", dir=assets) as staging:
        temporary = Path(staging) / destination.name
        temporary.write_bytes(raw)
        try:
            destination.hardlink_to(temporary)
        except FileExistsError:
            verifier.require(verifier.bounded_file(destination, 16_384) == raw, "Existing manifest differs")
    return {"manifest_sha256": hashlib.sha256(raw).hexdigest(), **manifest}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--public-source", type=Path, required=True)
    parser.add_argument("--public-commit", required=True)
    parser.add_argument("--macos-runtime", type=Path, required=True)
    parser.add_argument("--linux-runtime", type=Path, required=True)
    parser.add_argument("--qualification", type=Path, help="Private candidate report directory")
    args = parser.parse_args()
    try:
        receipt = create(args.assets, args.public_source, args.public_commit, {
            "macosx_15_0_arm64": args.macos_runtime,
            "manylinux_2_34_x86_64": args.linux_runtime,
        }, qualification=args.qualification)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(2, f"Manifest refused: {error}\n")
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
