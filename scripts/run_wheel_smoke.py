"""Run the installed public-wheel checks after preparing clean Python environments."""

from __future__ import annotations

import argparse
import json
import subprocess
import tomllib
from pathlib import Path

GATED_COMMANDS = (("index", ("arguments.json",)), ("swarm-start", ()))
ABSENT_MODULES = ("services", "index", "campaign")
BASE_COMMANDS = (("help", ("--help",)), ("account", ("account",)), ("login-help", ("login", "--help")))
REQUIRED_CHECKS = {
    "version", "help", "build_edition_public", "native_manifest_sha",
    "base:signin_modules_import", "base:import_all_modules", "absent:codex",
    "base:dspy_optional", "producer:dspy_callback", "base:describe_no_runtime",
    "base:bundled_packs", "base:native_agent_ui", "base:daemon_start", "base:describe",
    "base:daemon_stop",
    *(f"base:{name}" for name, _ in BASE_COMMANDS),
    *(f"gated:{name}" for name, _ in GATED_COMMANDS),
    *(f"absent:synth_code.{name}" for name in ABSENT_MODULES),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--producer-python", type=Path, required=True)
    parser.add_argument("--entry", type=Path, required=True)
    parser.add_argument("--project", type=Path, required=True)
    args = parser.parse_args()

    entry = json.loads(args.entry.read_text())
    project = tomllib.loads(args.project.read_text())["project"]
    packs = project["entry-points"]["synth_code.bundled_packs"]
    script = Path(__file__).with_name("public_wheel_smoke.py")
    completed = subprocess.run(
        [
            args.python.absolute(), "-I", script, entry["native_sha256"], json.dumps(GATED_COMMANDS),
            json.dumps(ABSENT_MODULES), json.dumps(BASE_COMMANDS), project["version"],
            json.dumps(sorted(packs)), args.producer_python.absolute(),
            "nightly" if ".dev" in project["version"] else "stable",
        ],
        check=True, capture_output=True, text=True, timeout=240,
    )
    report = json.loads(completed.stdout)
    print(json.dumps(report, sort_keys=True))
    checks = report["checks"]
    actual = {check["name"] for check in checks}
    if actual != REQUIRED_CHECKS or len(actual) != len(checks):
        raise SystemExit(f"Invalid smoke check set: missing={REQUIRED_CHECKS - actual}, unexpected={actual - REQUIRED_CHECKS}")
    if failures := [check["name"] for check in checks if check["passed"] is not True]:
        raise SystemExit(f"Failed installed wheel checks: {failures}")


if __name__ == "__main__":
    main()
