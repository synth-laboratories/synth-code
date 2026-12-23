"""Verify the exact wheel and the new public repository's PyPI signature."""

from __future__ import annotations

import argparse
import json
import re
import urllib.request
from pathlib import Path

from pypi_attestations import Attestation, Distribution, Provenance
from sigstore.verify import policy
from verify_publish import (
    PROJECT,
    Channel,
    REPOSITORY,
    bounded_file,
    require,
    verify,
)

IDENTITY = (
    f"https://github.com/{REPOSITORY}/.github/workflows/publish.yml@refs/heads/main"
)
PUBLISHER = {
    "kind": "GitHub",
    "repository": REPOSITORY,
    "workflow": "publish.yml",
    "environment": "pypi",
}
LIMIT = 1024 * 1024


def registry_signature(provenance: dict, local: dict, publisher: dict = PUBLISHER) -> dict:
    Provenance.model_validate(provenance)
    require(provenance["version"] == 1, "Unexpected provenance API version")
    bundles = provenance["attestation_bundles"]
    require(
        len(bundles) == 1 and bundles[0]["publisher"] == publisher,
        "Unexpected PyPI publisher identity",
    )
    attestations = bundles[0]["attestations"]
    require(
        attestations == [local],
        "Registry signature differs from the selected attestation",
    )
    return attestations[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--tag")
    parser.add_argument("--version", help="Required for nightly. Stable defaults to the version in --tag.")
    parser.add_argument("--channel", type=Channel, choices=list(Channel), default=Channel.STABLE)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--registry", action="store_true")
    args = parser.parse_args()
    require(
        re.fullmatch(r"[1-9][0-9]*", args.repository_id), "Invalid GitHub repository ID"
    )
    manifest = verify(
        args.assets, args.tag, args.manifest_sha256, repo=args.repo,
        version=args.version, channel=args.channel,
    )
    version = manifest["version"]
    nightly = args.channel is Channel.NIGHTLY
    branch = "refs/heads/nightly" if nightly else "refs/heads/main"
    publisher = PUBLISHER | ({"workflow": "nightly.yml", "environment": "pypi-nightly"} if nightly else {})
    identity_uri = f"https://github.com/{REPOSITORY}/.github/workflows/{publisher['workflow']}@{branch}"
    identity = policy.AllOf(
        [
            policy.OIDCIssuerV2("https://token.actions.githubusercontent.com"),
            policy.Identity(identity=identity_uri),
            policy.OIDCSourceRepositoryURI(f"https://github.com/{REPOSITORY}"),
            policy.OIDCSourceRepositoryIdentifier(args.repository_id),
            policy.OIDCSourceRepositoryRef(branch),
            policy.OIDCBuildConfigURI(identity_uri),
        ]
    )
    for listed in manifest["wheels"]:
        filename = listed["filename"]
        local = json.loads(bounded_file(args.assets / f"{filename}.publish.attestation", LIMIT))
        attestation = local
        if args.registry:
            endpoint = f"https://pypi.org/integrity/{PROJECT}/{version}/{filename}/provenance"
            with urllib.request.urlopen(endpoint, timeout=30) as response:
                raw = response.read(LIMIT + 1)
            require(len(raw) <= LIMIT, "PyPI provenance exceeds its size limit")
            attestation = registry_signature(json.loads(raw), local, publisher)
            with (args.assets / f"{filename}.registry-provenance.json").open("xb") as stream:
                stream.write(raw)
        predicate, body = Attestation.model_validate(attestation).verify(
            identity, Distribution.from_file(args.assets / filename)
        )
        require(
            predicate == "https://docs.pypi.org/attestations/publish/v1" and body in (None, {}),
            f"Unexpected attestation predicate for {filename}",
        )
    print(
        json.dumps(
            {
                "verified": True,
                "registry": args.registry,
                "repository_id": args.repository_id,
                "publisher": publisher,
                "wheel_sha256": {w["filename"]: w["sha256"] for w in manifest["wheels"]},
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
