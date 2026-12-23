"""Read-only runtime catalog for the optional Synth Econ pack."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass

__all__ = ["main"]

# Where the published packages stand. The commit is the one FE94 v1 was opened and replayed from.
PUBLIC_REPOSITORY = "https://github.com/synth-laboratories/econ"
_COMMIT = "80584937dbb43481f3a604efb89e5ff7467acde9"
_PUBLISHED = f"{PUBLIC_REPOSITORY}/tree/{_COMMIT}/solutions"


@dataclass(frozen=True, slots=True)
class PublishedPackage:
    """One published version at the fixed commit, and the digest `reproduce open` must find there."""

    problem: str
    version: str
    manifest_sha256: str

    @property
    def url(self) -> str:
        return f"{_PUBLISHED}/{self.problem}/{self.version}"

    def fetch(self) -> dict[str, str]:
        checkout = f"git clone {PUBLIC_REPOSITORY} econ && git -C econ checkout --detach {_COMMIT}"
        return {
            "clone": checkout,
            "folder": f"econ/solutions/{self.problem}/{self.version}",
            "manifest_sha256": self.manifest_sha256,
        }


_FE94 = PublishedPackage(
    "FE94", "v1", "a56281dcec4086bbb3428cffc6b7ef75f09322123e3b178cd297ced32e107d2b"
)

PUBLIC_EXAMPLES = [
    {
        "title": "Random Preferences Single-Peaked on Some Common Axis",
        "summary": "FE94 · a counterexample with four alternatives, proved in Lean",
        "url": _FE94.url,
        "field": "Choice theory",
        "version": _FE94.version,
        "review": "Human technical review pending",
        "fetch": _FE94.fetch(),
    },
]

CATALOG = {
    "name": "Synth Econ",
    "url": _PUBLISHED,
    "benchmark_url": PUBLIC_REPOSITORY,
}


def main() -> None:
    request = json.load(sys.stdin)
    if (
        type(request) is not dict
        or set(request) != {"version", "pack", "verb", "arguments", "context"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["pack"] != "econ"
        or request["verb"] != "catalog"
        or request["arguments"] != {}
    ):
        result = {"version": 1, "error": {"code": "econ_request_invalid"}}
    else:
        result = {"version": 1, "result": CATALOG}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
