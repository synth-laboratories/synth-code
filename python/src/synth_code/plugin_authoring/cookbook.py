"""Public, local recipe catalog for the author CLI. See SUB-1962 and SUB-1926.

Prompts are ephemeral. Only source templates, skill identifiers, an approved
objective reference and synthetic examples may enter the draft.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from pathlib import Path

from ..plugin_sdk import (
    PUBLIC_SDK_API_VERSION,
    Capability,
    GrantRequestSpec,
    VerifiedBundle,
    build_compat_examples,
    load_plugin_manifest,
)
from ..versioning import HOST_RELEASE
from .draft_resume import Recipe

__all__ = ("RECIPES", "archive_recipe", "catalog", "sample", "suggest")

RECIPES = ("headless-scorer", "craftax", "trial-chart")

_TOOL = {
    "headless-scorer": "score_pair",
    "craftax": "craftax_evaluate",
    "trial-chart": "compare_trial",
}
_PAIRS = ((11, 16), (18, 12), (13, 21))

# Archive-only. The board ships its own browser assets, outside the draft source allowlist.
_BOARD_ROWS = (
    b'{"board_id":"board-42","revision":40,"row_id":"row-2","cells":[3,7],"annotation":""}\n',
    b'{"board_id":"board-42","revision":40,"row_id":"row-1","cells":[1,2],"annotation":""}\n',
    b'{"board_id":"board-42","revision":41,"row_id":"row-2","cells":[3,7],"annotation":"R2 - 3 R1 = [0, 1]"}\n',
)
_BOARD_GRANTS = GrantRequestSpec(
    capabilities=frozenset({Capability.UI_SLOTS, Capability.EVENT_SUBSCRIBE}), max_compute_usd=0.0
)


def suggest(prompt: str) -> dict[str, object]:
    if type(prompt) is not str or not 1 <= len(prompt.strip()) <= 2048:
        raise ValueError("expected a bounded local recipe request")
    normalized = prompt.strip().lower()
    tokens = set(re.findall(r"[a-z]+", normalized))
    if normalized in RECIPES:
        selected = normalized
    elif tokens & {"chart", "plot", "line", "changes", "dashboard", "trend", "series"}:
        selected = "trial-chart"
    elif tokens & {"craftax", "achievements", "survival"}:
        selected = "craftax"
    elif tokens & {"score", "delta", "compare", "scorer"}:
        selected = "headless-scorer"
    else:
        return {"exact": False, "suggested": None, "recipes": list(RECIPES)}
    return {"exact": normalized == selected, "suggested": selected, "recipes": list(RECIPES)}


def sample(name: str, index: int) -> bytes:
    if type(index) is not int or index not in range(len(_PAIRS)):
        raise ValueError("unknown synthetic sample")
    if name == "whiteboard":
        return _BOARD_ROWS[index]
    if index == 0 and name == "craftax":
        return b'{"trial_id":"sample","baseline":[],"candidate":[]}'
    if index == 0 and name == "headless-scorer":
        return b'{"run_id":"sample","baseline":1,"candidate":2}'
    baseline, candidate = _PAIRS[index]
    if name == "craftax":
        body = {
            "trial_id": f"sample-{index}",
            **{
                side: [
                    {"seed": seed, "survival_steps": value + seed, "achievements": 1}
                    for seed in range(3)
                ]
                for side, value in (("baseline", baseline), ("candidate", candidate))
            },
        }
    elif name in ("headless-scorer", "trial-chart"):
        body = {"run_id": f"sample-{index}", "baseline": baseline, "candidate": candidate}
    else:
        raise ValueError("unsupported recipe")
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def archive_recipe(bundle: VerifiedBundle) -> tuple[Recipe, bytes, str | None]:
    """Return a host-selected sample tool, exact fixture and optional display projection."""
    name = bundle.metadata.plugin_id
    if name != "whiteboard":
        recipe, _, fixture = catalog(name, "local-try")
        return recipe, fixture, None

    manifest = bundle.manifest
    if manifest is None or manifest.grants != _BOARD_GRANTS:
        raise ValueError("unexpected whiteboard grants")
    tool = next((tool for tool in manifest.tools if tool.id == "inspect_row"), None)
    if tool is None or tool.compute_exposure != "read_only_local":
        raise ValueError("expected local row inspection")
    fixture = sample(name, 0)
    if bundle.payload_files.get("fixtures/sample.json") != fixture:
        raise ValueError("unexpected whiteboard fixture")
    recipe = Recipe(
        "plugin-author", name, "matrix-v1", HOST_RELEASE, PUBLIC_SDK_API_VERSION,
        tool.id, hashlib.sha256(fixture).hexdigest(), "local-try",
    )
    return recipe, fixture, "selected_row"


def catalog(name: str, objective: str) -> tuple[Recipe, dict[str, str], bytes]:
    if name not in RECIPES:
        raise ValueError("recipe unavailable")
    with tempfile.TemporaryDirectory(prefix="draft-cookbook-") as temporary:
        if name == "trial-chart":
            files = dict(_CHART)
            root = Path(temporary)
            for path, text in files.items():
                (root / path).parent.mkdir(exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")
        else:
            key = {"headless-scorer": "backend_only_good", "craftax": "multi_client_good"}[name]
            root = build_compat_examples(Path(temporary)).good[key]
            files = {
                path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
                for pattern in (
                    "*.py",
                    "plugin.toml",
                    "SKILL.md",
                    "views/*.toml",
                    "tests/test_*.py",
                )
                for path in root.glob(pattern)
            }
        manifest = load_plugin_manifest(root)
    if manifest.id != name:
        raise ValueError("cookbook identity mismatch")
    fixtures = [sample(name, i).decode() for i in range(len(_PAIRS))]
    # Preserve the original cookbook identity for the two pre-existing templates.
    pinned = [files, fixtures] if name == "trial-chart" else files
    digest = hashlib.sha256(json.dumps(pinned, sort_keys=True).encode()).hexdigest()
    fixture = fixtures[0].encode()
    skill = "compare_trial" if name == "trial-chart" else "plugin-author"
    recipe = Recipe(
        skill,
        name,
        f"{manifest.version}-{digest}",
        HOST_RELEASE,
        PUBLIC_SDK_API_VERSION,
        _TOOL[name],
        hashlib.sha256(fixture).hexdigest(),
        objective,
    )
    return recipe, files, fixture


_CHART = {
    "plugin.toml": """id = "trial-chart"
version = "0.1.0"
sdk_api = 1
min_host_version = "0.0.9"
kind = "multi_client"
activation = "explicit"
description = "Compare two measurements in the selected trial."
author = "Local researcher"
entrypoint = "plugin.py:register"
surfaces = ["headless","tui","desktop","rex"]
platforms = ["any"]
[grants]
capabilities = ["ui_slots"]
workspace_access = "none"
network = false
compute_mode = "disabled"
max_compute_usd = 0.0
[[skills]]
id = "compare_trial"
path = "SKILL.md"
audience = "agent"
description = "Compare a selected pair of scores."
[[tools]]
id = "compare_trial"
name = "compare_trial"
description = "Measure the change in a paired trial."
approval = "read"
input_schema_ref = "trial"
output_schema_ref = "comparison"
compute_exposure = "read_only_local"
[[data_sources]]
id = "trials"
dialect = "paired_scores"
dialect_version = 1
schema_ref = "comparison"
transport = "latest_value"
max_payload_bytes = 2048
[schemas.trial]
type = "object"
additionalProperties = false
required = ["run_id","baseline","candidate"]
[schemas.trial.properties]
run_id = { type="string", maxLength=64 }
baseline = { type="integer", minimum=0, maximum=10000 }
candidate = { type="integer", minimum=0, maximum=10000 }
[schemas.comparison]
type = "object"
additionalProperties = false
required = ["run_id","baseline","candidate","delta"]
[schemas.comparison.properties]
run_id = { type="string", maxLength=64 }
baseline = { type="integer", minimum=0, maximum=10000 }
candidate = { type="integer", minimum=0, maximum=10000 }
delta = { type="integer", minimum=-10000, maximum=10000 }
""",
    "views/trial.toml": """id = "trial"
title = "Paired scores"
source_id = "trials"
primitive = "series"
density = "compact"
surfaces = ["headless","tui","desktop","rex"]
text_fallback = "{run_id} · {baseline} → {candidate} · Δ {delta}"
fields = ["baseline","candidate","delta"]
[units]
baseline = "points"
candidate = "points"
delta = "points"
""",
    "SKILL.md": """# Compare a trial

Use compare_trial on the selected synthetic pair. The delta is candidate minus baseline.
A single pair describes the sample and does not establish statistical significance.
""",
    "plugin.py": """from __future__ import annotations

from synth_code.plugin_sdk import PluginContext


def register(ctx: PluginContext) -> None:
    def compare(row):
        return {**row, "delta": row["candidate"] - row["baseline"]}

    ctx.register_tool("compare_trial", compare)
""",
}
