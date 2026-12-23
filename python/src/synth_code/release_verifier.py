"""Judge one PyPI attestation. release_check.py runs this in the environment release_check.lock builds.

Reads a request from standard input and prints one Verdict. Nothing here opens a connection:
the trust root is the one inside the locked sigstore package.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cryptography.x509 import Certificate, ObjectIdentifier
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pypi_attestations import Attestation, ConversionError, Provenance
from sigstore.errors import VerificationError
from sigstore.models import TrustedRoot
from sigstore.verify import Verifier, policy

sys.path.append(str(Path(__file__).parent))
from release_check import Publisher, Verdict  # noqa: E402 - isolated mode leaves this folder out of the path

ISSUER = "https://token.actions.githubusercontent.com"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CheckRequest(_Strict):
    provenance: str
    filename: str
    sha256: str
    publisher: Publisher
    trusted_root: str | None


class Subject(_Strict):
    name: str
    digest: dict[str, str]


class Statement(_Strict):
    kind: Literal["https://in-toto.io/Statement/v1"] = Field(alias="_type")
    subject: list[Subject]
    predicate_type: Literal["https://docs.pypi.org/attestations/publish/v1"] = Field(alias="predicateType")
    predicate: Literal[None]


class DeploymentEnvironment(policy._SingleX509ExtPolicyV2):
    """The GitHub environment the job ran in; sigstore has no class for this claim yet."""

    oid = ObjectIdentifier("1.3.6.1.4.1.57264.1.23")


class WrongPublisher(VerificationError):
    """The certificate is genuine and names someone else."""


@dataclass(frozen=True, slots=True)
class PublisherPolicy:
    publisher: Publisher

    def verify(self, cert: Certificate) -> None:
        expected = self.publisher
        repository = f"https://github.com/{expected.repository}"
        workflow = f"{repository}/.github/workflows/{expected.workflow}@{expected.ref}"
        try:
            policy.AllOf([
                policy.OIDCIssuerV2(ISSUER),
                policy.Identity(identity=workflow),
                policy.OIDCBuildConfigURI(workflow),
                policy.OIDCSourceRepositoryURI(repository),
                policy.OIDCSourceRepositoryIdentifier(expected.repository_id),
                policy.OIDCSourceRepositoryOwnerIdentifier(expected.owner_id),
                policy.OIDCSourceRepositoryRef(expected.ref),
                DeploymentEnvironment(expected.environment),
            ]).verify(cert)
        except VerificationError as cause:
            raise WrongPublisher(str(cause)) from cause


def _only_attestation(raw: str) -> Attestation:
    """The release workflow uploads one attestation per wheel; anything else is not ours."""
    bundles = Provenance.model_validate_json(raw).attestation_bundles
    if len(bundles) != 1 or len(bundles[0].attestations) != 1:
        raise ValueError("expected one attestation")
    return bundles[0].attestations[0]


def judge(request: CheckRequest) -> Verdict:
    try:
        bundle = _only_attestation(request.provenance).to_bundle()
    except (ValueError, ConversionError):
        return Verdict.MALFORMED
    verifier = Verifier.production(offline=True) if request.trusted_root is None else Verifier(
        trusted_root=TrustedRoot.from_file(request.trusted_root)
    )
    try:
        _, payload = verifier.verify_dsse(bundle, PublisherPolicy(request.publisher))
    except WrongPublisher:
        return Verdict.PUBLISHER_MISMATCH
    except VerificationError:
        return Verdict.SIGNATURE_INVALID
    try:
        statement = Statement.model_validate_json(payload)
    except ValidationError:
        return Verdict.MALFORMED
    named = [(subject.name, subject.digest) for subject in statement.subject]
    if named != [(request.filename, {"sha256": request.sha256})]:
        return Verdict.WHEEL_MISMATCH
    return Verdict.VERIFIED


if __name__ == "__main__":
    print(judge(CheckRequest.model_validate_json(sys.stdin.read())))
