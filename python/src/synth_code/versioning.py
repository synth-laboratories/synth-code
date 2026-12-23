"""Name the kind of build a Synth Code version is: a release, a public nightly or a local build.

A public wheel carries exactly one of three version forms (SYN-6683, SYN-6684):

- release ``X.Y.Z``, published by the owner-run release flow;
- nightly ``X.Y.Z.devYYYYMMDDNN``, published only by the public nightly workflow. The date is the
  UTC build day and ``NN`` counts builds on that day, so a same-day rebuild sorts after the first;
- local ``X.Y.Z.dev0+g<12 hex>``, built on our own machines from one commit and never published.
  PyPI refuses any version with a ``+`` label, and so does the installer.

The source tree carries the unstamped base ``X.Y.Z.dev0`` between releases; a build stamps the
final version into its export only. Any version that is not a release or a nightly reports itself
as a local build.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum

__all__ = [
    "HOST_RELEASE",
    "BuildKind",
    "VersionRefused",
    "build_kind",
    "dev_base",
    "local_version",
    "nightly_version",
    "stamped_kind",
]

# The release this source belongs to, also in its nightly and local builds. It is written here and
# not read from the package metadata, because a sandboxed plugin worker and the notebook inside the
# Mac app have none. tests/test_one_release.py holds every other place that names the release to it.
HOST_RELEASE = "0.0.7"

RELEASE = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
NIGHTLY = re.compile(r"\d+\.\d+\.\d+\.dev\d{4}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{2}", re.ASCII)
LOCAL = re.compile(r"\d+\.\d+\.\d+\.dev0\+g[0-9a-f]{12}", re.ASCII)
DEV_BASE = re.compile(r"(?P<release>\d+\.\d+\.\d+)\.dev0", re.ASCII)
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", re.ASCII)
COMMIT_LABEL_CHARS = 12
NIGHTLY_SERIAL_MAX = 99


class BuildKind(StrEnum):
    STABLE = "stable"
    NIGHTLY = "nightly"
    LOCAL = "local"


class VersionRefused(ValueError):
    """A version cannot be stamped or shipped in a public wheel: code, stage and cause."""

    stage = "version"

    def __init__(self, code: str, cause: str):
        self.code, self.cause = code, cause
        super().__init__(f"{code}: stage={self.stage}: {cause}")


def build_kind(version: str) -> BuildKind:
    """The kind of build ``version`` names; a version of no published form is local."""
    if RELEASE.fullmatch(version):
        return BuildKind.STABLE
    if NIGHTLY.fullmatch(version):
        return BuildKind.NIGHTLY
    return BuildKind.LOCAL


def stamped_kind(version: str) -> BuildKind:
    """The kind of a version a public wheel may carry; refuse an unstamped or unknown form."""
    if LOCAL.fullmatch(version):
        return BuildKind.LOCAL
    kind = build_kind(version)
    if kind is BuildKind.LOCAL:
        raise VersionRefused(
            "version_unstamped",
            f"{version!r} is not a release (X.Y.Z), a nightly (X.Y.Z.devYYYYMMDDNN) "
            "or a stamped local build (X.Y.Z.dev0+g<12 hex>)",
        )
    return kind


def dev_base(version: str) -> str:
    """The release ``X.Y.Z`` that the source base version ``X.Y.Z.dev0`` leads to."""
    match = DEV_BASE.fullmatch(version)
    if match is None:
        raise VersionRefused("version_not_dev_base", f"{version!r}: dev builds stamp a base version X.Y.Z.dev0")
    return match["release"]


def local_version(base: str, commit: str) -> str:
    """The local build version of ``commit``: ``X.Y.Z.dev0+g<first 12 hex>``."""
    if not COMMIT.fullmatch(commit):
        raise VersionRefused("commit_invalid", f"{commit!r} is not a full git commit id")
    return f"{dev_base(base)}.dev0+g{commit[:COMMIT_LABEL_CHARS]}"


def nightly_version(base: str, day: date, serial: int) -> str:
    """The nightly version for the ``serial``-th build on UTC ``day``: ``X.Y.Z.devYYYYMMDDNN``."""
    if not 0 <= serial <= NIGHTLY_SERIAL_MAX:
        raise VersionRefused("nightly_serial_out_of_range", f"serial {serial} is outside 0..{NIGHTLY_SERIAL_MAX}")
    return f"{dev_base(base)}.dev{day:%Y%m%d}{serial:02d}"
