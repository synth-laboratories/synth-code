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
    REPOSITORY,
    VERSION,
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


def registry_signature(provenance: dict, local: dict) -> dict:
    Provenance.model_validate(provenance)
    require(provenance["version"] == 1, "Unexpected provenance API version")
    bundles = provenance["attestation_bundles"]
    require(
        len(bundles) == 1 and bundles[0]["publisher"] == PUBLISHER,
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
    parser.add_argument("--tag", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--registry", action="store_true")
    args = parser.parse_args()
    require(
        re.fullmatch(r"[1-9][0-9]*", args.repository_id), "Invalid GitHub repository ID"
    )
    manifest = verify(args.assets, args.tag, args.manifest_sha256, repo=args.repo)
    identity = policy.AllOf(
        [
            policy.OIDCIssuerV2("https://token.actions.githubusercontent.com"),
            policy.Identity(identity=IDENTITY),
            policy.OIDCSourceRepositoryURI(f"https://github.com/{REPOSITORY}"),
            policy.OIDCSourceRepositoryIdentifier(args.repository_id),
            policy.OIDCSourceRepositoryRef("refs/heads/main"),
            policy.OIDCBuildConfigURI(IDENTITY),
        ]
    )
    for listed in manifest["wheels"]:
        filename = listed["filename"]
        local = json.loads(bounded_file(args.assets / f"{filename}.publish.attestation", LIMIT))
        attestation = local
        if args.registry:
            endpoint = f"https://pypi.org/integrity/{PROJECT}/{VERSION}/{filename}/provenance"
            with urllib.request.urlopen(endpoint, timeout=30) as response:
                raw = response.read(LIMIT + 1)
            require(len(raw) <= LIMIT, "PyPI provenance exceeds its size limit")
            attestation = registry_signature(json.loads(raw), local)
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
                "publisher": PUBLISHER,
                "wheel_sha256": {w["filename"]: w["sha256"] for w in manifest["wheels"]},
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
