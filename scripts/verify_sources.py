#!/usr/bin/env python3
"""Verify the complete vendored Temper file set, including both manifests."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def verify(vendor: Path) -> int:
    source = json.loads((vendor / "SOURCE.json").read_bytes())
    if (source["revision"] != "118bb6f62354301cd76e2cd7c54ce0c97058a738"
            or source["repository"] != "https://github.com/nerdsane/temper"):
        raise ValueError("unexpected Temper source")
    expected = {item["path"]: item["sha256"] for item in source["files"]}
    required = {"LICENSE-MIT", "LICENSE-APACHE", "Cargo.toml", "UPSTREAM-Cargo.toml"}
    if len(expected) != len(source["files"]) or not required <= expected.keys():
        raise ValueError("duplicate or missing Temper record")
    if expected["Cargo.toml"] != source["adapted_manifest_sha256"]:
        raise ValueError("inconsistent adapted manifest")
    actual = {}
    for path in vendor.rglob("*"):
        if path.is_symlink():
            raise ValueError("unexpected link in Temper sources")
        if path.is_file() and path != vendor / "SOURCE.json":
            actual[path.relative_to(vendor).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError("Temper inventory or file digest mismatch")
    return len(actual)


if __name__ == "__main__":
    print(f"Verified {verify(ROOT / 'vendor/temper')} vendored files")
