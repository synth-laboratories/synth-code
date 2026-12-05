#!/usr/bin/env python3
"""Emit the SDK lifecycle edges from the Temper plugin specification."""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "specs/plugin.ioa.toml"
OUTPUT = ROOT / "synth_code_plugins/_sdk/lifecycle_generated.py"


def render() -> str:
    model = tomllib.loads(SPEC.read_text(encoding="utf-8"))
    automaton = model["automaton"]
    states = set(automaton["states"])
    if automaton["name"] != "plugin" or automaton["initial"] != "discovered":
        raise ValueError("Unexpected SDK plugin lifecycle identity")
    transitions = {}
    for action in model["action"]:
        if set(action) != {"name", "from", "to"}:
            raise ValueError(
                f"SDK transition requires explicit unguarded edges: {action}"
            )
        for source in action["from"]:
            edge = (source, action["name"])
            if (
                source not in states
                or action["to"] not in states
                or edge in transitions
            ):
                raise ValueError(f"Inconsistent plugin edge {edge}")
            transitions[edge] = action["to"]
    lines = [
        '"""Generated from specs/plugin.ioa.toml by scripts/generate_plugin_lifecycle.py."""',
        "",
        "TRANSITIONS = {",
    ]
    lines.extend(
        f'    ("{source}", "{action}"): "{target}",'
        for (source, action), target in sorted(transitions.items())
    )
    return "\n".join([*lines, "}", ""])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    expected = render()
    if args.check:
        if OUTPUT.read_text(encoding="utf-8") != expected:
            raise SystemExit(f"Regenerate {OUTPUT.relative_to(ROOT)}")
    else:
        OUTPUT.write_text(expected, encoding="utf-8")


if __name__ == "__main__":
    main()
