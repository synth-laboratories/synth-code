"""Read-only runtime catalog for the optional Synth Econ pack."""

from __future__ import annotations

import json
import sys

__all__ = ["main"]

PUBLIC_EXAMPLES = [
    {
        "title": "Path Dependence under Limited Recall",
        "summary": "Public benchmark solution T01",
        "url": "https://www.usesynth.ai/econ/proofs/T01/",
        "field": "Learning",
        "version": "Benchmark",
        "review": "Public proof",
    },
    {
        "title": "Revealed Preference with an Unknown Axis",
        "summary": "Public benchmark solution T12",
        "url": "https://www.usesynth.ai/econ/proofs/T12/",
        "field": "Choice theory",
        "version": "Benchmark",
        "review": "Public proof",
    },
]

CATALOG = {
    "name": "Synth Econ",
    "url": "https://www.usesynth.ai/econ#research-results",
    "benchmark_url": "https://www.usesynth.ai/econ#results",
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
