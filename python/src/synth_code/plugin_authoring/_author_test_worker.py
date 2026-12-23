"""Run one plugin's hooks, tools and own tests inside the backend sandbox."""

from __future__ import annotations

import os
from pathlib import Path

from ..plugin_runtime.sandbox_child import answer_once
from ..plugin_sdk import run_author_suite


def _answer(request: dict[str, object]) -> dict[str, object]:
    plugin = Path(str(request["plugin"]))
    # Relative paths in `tests/inputs` name the plugin's own files.
    os.chdir(plugin)
    return dict(run_author_suite(plugin, authorized=True).to_dict())


if __name__ == "__main__":
    answer_once(_answer)
