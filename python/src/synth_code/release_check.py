"""Who published a release: the check the installer makes before it opens a wheel.

PyPI keeps an attestation beside each wheel, signed by the workflow that uploaded it. This
module fetches it and has release_verifier.py judge it in an environment of its own, built
from release_check.lock. Both files ship beside installer.py on the release site and in the
wheel, so this module imports the standard library only.
"""

from __future__ import annotations

import errno
import json
import ssl
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

if __package__:
    from .install_errors import InstallRefused, connection_refusal
else:
    from install_errors import InstallRefused, connection_refusal

__all__ = [
    "NIGHTLY_PUBLISHER", "PYPI", "STABLE_PUBLISHER", "PackageIndex",
    "Publisher", "Verdict", "WheelIdentity", "check_publisher", "locked_environment",
]

BY_HAND = "https://github.com/synth-laboratories/synth-code/blob/main/docs/INSTALL.md#check-a-release-by-hand"
USER_AGENT = "synth-code-installer"
# Caps and timeouts, mirrored in limits.toml (source = "installer").
PROVENANCE_BYTES_MAX = 1024 * 1024
PROVENANCE_TIMEOUT_SECONDS = 20
VERIFIER_TIMEOUT_SECONDS = 60


@dataclass(frozen=True, slots=True)
class Publisher:
    """The one workflow allowed to publish a channel, as GitHub names it in the certificate."""

    workflow: str
    ref: str
    environment: str
    repository: str = "synth-laboratories/synth-code"
    # GitHub never reuses these numbers, so a name registered again by someone else fails.
    repository_id: str = "1436450053"
    owner_id: str = "183470322"


STABLE_PUBLISHER = Publisher("publish.yml", "refs/heads/main", "pypi")
NIGHTLY_PUBLISHER = Publisher("nightly.yml", "refs/heads/nightly", "pypi-nightly")


@dataclass(frozen=True, slots=True)
class PackageIndex:
    """The package index and the Sigstore root that vouches for its attestations."""

    url: str
    trusted_root: Path | None = None  # None: the root inside the locked sigstore package.

    @property
    def simple(self) -> str:
        return f"{self.url}/simple"


PYPI = PackageIndex("https://pypi.org")
# A Python that is already there is used from this range. Without one, uv downloads the version the package
# checks install the public wheel on, never the newest. scripts/pin_installer.py copies both into install.sh.
PYTHON_ACCEPTED = "cpython>=3.11,<3.15"
PYTHON_TESTED = "3.14"


@dataclass(frozen=True, slots=True)
class WheelIdentity:
    version: str
    filename: str
    sha256: str


class Verdict(StrEnum):
    """Everything release_verifier.py can answer."""

    VERIFIED = "verified"
    MALFORMED = "attestation_malformed"
    SIGNATURE_INVALID = "attestation_signature_invalid"
    PUBLISHER_MISMATCH = "publisher_mismatch"
    WHEEL_MISMATCH = "attestation_wheel_mismatch"


_REFUSALS = {
    Verdict.MALFORMED: "PyPI's record of who published it could not be read.",
    Verdict.SIGNATURE_INVALID: "The signature on its publishing record is not valid.",
    Verdict.PUBLISHER_MISMATCH: "It was signed by someone other than the Synth Code release workflow.",
    Verdict.WHEEL_MISMATCH: "Its publishing record is for a different file.",
}

RunUv = Callable[[Sequence[str]], str]


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises the redirect as the HTTPError it is.


def _python(run_uv: RunUv) -> str:
    """What to ask uv for. Its list is empty, not an error, when nothing installed fits."""
    return PYTHON_ACCEPTED if run_uv(["python", "list", "--only-installed", PYTHON_ACCEPTED]) else PYTHON_TESTED


def locked_environment(run_uv: RunUv, environment: Path, lock: Path, index: PackageIndex) -> None:
    """Create an environment holding exactly the files whose hashes the lock lists."""
    run_uv(["venv", "--no-project", "--python", _python(run_uv), str(environment)])
    run_uv([
        "pip", "install", "--python", str(environment), "--require-hashes", "--only-binary", ":all:",
        "--compile-bytecode", "--default-index", index.simple, "--requirements", str(lock),
    ])


def _refused(code: str, stage: str, version: str, reason: str) -> InstallRefused:
    return InstallRefused(code, stage, (
        f"Could not confirm who published Synth Code {version}. {reason} Check by hand: {BY_HAND}."
    ))


def _provenance(wheel: WheelIdentity, index: PackageIndex) -> str:
    url = f"{index.url}/integrity/synth-code/{wheel.version}/{wheel.filename}/provenance"
    opener = build_opener(_NoRedirects, HTTPSHandler(context=ssl.create_default_context()))
    try:
        with opener.open(Request(url, headers={"User-Agent": USER_AGENT}), timeout=PROVENANCE_TIMEOUT_SECONDS) as reply:
            raw = reply.read(PROVENANCE_BYTES_MAX + 1)
    except OSError as cause:
        if isinstance(cause, HTTPError) and cause.code == 404:
            raise _refused("attestation_missing", "publisher", wheel.version, "PyPI has no publishing record for it.") from cause
        raise connection_refusal("publisher", urlparse(index.url).netloc, cause) from cause
    if len(raw) > PROVENANCE_BYTES_MAX:
        raise _refused(Verdict.MALFORMED, "publisher", wheel.version, _REFUSALS[Verdict.MALFORMED])
    return raw.decode("utf-8", errors="replace")


def check_publisher(
    wheel: WheelIdentity, publisher: Publisher, *, index: PackageIndex, run_uv: RunUv, scratch: Path,
) -> None:
    """Return only when the release workflow signed for exactly this wheel."""
    provenance = _provenance(wheel, index)
    environment = scratch / "verifier"
    here = Path(__file__)
    locked_environment(run_uv, environment, here.with_name("release_check.lock"), index)
    request = json.dumps({
        "provenance": provenance, "filename": wheel.filename, "sha256": wheel.sha256,
        "publisher": asdict(publisher),
        "trusted_root": str(index.trusted_root) if index.trusted_root is not None else None,
    })
    # An empty home: a Sigstore root cached in the user's own must not decide this.
    home = scratch / "verifier-home"
    home.mkdir()
    try:
        done = subprocess.run(
            [environment / "bin" / "python", "-I", here.with_name("release_verifier.py")],
            input=request, capture_output=True, text=True, check=False,
            timeout=VERIFIER_TIMEOUT_SECONDS, env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        )
    except subprocess.TimeoutExpired as cause:
        raise _refused("verifier_timeout", "publisher", wheel.version, "The check took too long.") from cause
    except OSError as cause:
        code = "disk_full" if cause.errno == errno.ENOSPC else "verifier_failed"
        raise _refused(code, "publisher", wheel.version, "The check could not run.") from cause
    try:
        verdict = Verdict(done.stdout.strip())
    except ValueError as cause:
        raise _refused(
            "verifier_failed", "publisher", wheel.version, f"The check stopped with exit code {done.returncode}.",
        ) from cause
    if verdict is not Verdict.VERIFIED or done.returncode != 0:
        raise _refused(verdict, "publisher", wheel.version, _REFUSALS.get(verdict, "The check did not finish."))
