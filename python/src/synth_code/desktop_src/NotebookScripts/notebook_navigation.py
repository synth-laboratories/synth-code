"""Bundled terminal adapter for private notebooks. Uses the Rex/TUI handlers."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from synth_code.notebook_navigation import parsers, run_cli, run_slash
from synth_code.notebook_transport import offline

__all__ = ("main",)


def main() -> int:
    offline()
    parser = argparse.ArgumentParser(prog="SynthCodeNotebook --notebook")
    parser.add_argument("workspace", type=Path)
    parsers(parser)
    if len(sys.argv) == 5 and sys.argv[2] == "--attached":
        workspace, _, thread_id, command = sys.argv[1:]
        if not Path(workspace).is_absolute() or not command.startswith("/notebook "):
            parser.error("absolute project and /notebook command required")
        print(run_slash(workspace, thread_id, command.removeprefix("/notebook ")))
        return 0
    args = parser.parse_args()
    if not args.workspace.is_absolute():
        parser.error("absolute project required")
    return run_cli(vars(args))


if __name__ == "__main__":
    raise SystemExit(main())
