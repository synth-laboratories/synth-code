"""Known-good and deliberately incompatible example plugins for SUB-605 compatibility verification."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .scaffold import scaffold_plugin

__all__ = (
    "CompatExampleSet",
    "build_compat_examples",
)


@dataclass(frozen=True, slots=True)
class CompatExampleSet:
    good: dict[str, Path]
    incompatible: dict[str, Path]


def _write_files(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in sorted(files.items()):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    return root


def _data_only_manifest(plugin_id: str = "metrics-card") -> str:
    return f'''id = "{plugin_id}"
version = "1.0.0"
sdk_api = 1
min_host_version = "0.0.6"
kind = "data_only"
activation = "explicit"
description = "Read-only declarative metrics summary card."
author = "example-author"
surfaces = ["headless", "tui", "desktop", "pill"]
platforms = ["any"]

[grants]
capabilities = ["ui_slots"]
workspace_access = "none"
network = false
compute_mode = "disabled"

[[data_sources]]
id = "summary_metrics"
dialect = "metrics_summary"
dialect_version = 1
schema_ref = "summary_state"
transport = "latest_value"
max_payload_bytes = 4096

[[views]]
id = "summary_card"
title = "Summary Card"
source_id = "summary_metrics"
primitive = "card"
density = "compact"
surfaces = ["headless", "tui", "desktop", "pill"]
text_fallback = "Score delta: {{delta}} ({{status}})"
pill_summary_template = "Delta {{delta}}"
fields = ["delta", "status"]

[schemas.summary_state]
type = "object"
additionalProperties = false
required = ["delta", "status"]

[schemas.summary_state.properties.delta]
type = ["number", "null"]

[schemas.summary_state.properties.status]
type = "string"
'''


def _backend_only_files(plugin_id: str = "headless-scorer", *, bad_rpc_output: bool = False) -> dict[str, str]:
    plugin_toml = f'''id = "{plugin_id}"
version = "1.0.0"
sdk_api = 1
min_host_version = "0.0.6"
kind = "backend_only"
activation = "explicit"
description = "Headless backend scorer with typed RPC and event trigger."
author = "example-author"
entrypoint = "plugin.py:register"
surfaces = ["headless"]
platforms = ["darwin-arm64", "linux-x86_64", "any"]

[grants]
capabilities = ["workspace_read", "event_subscribe", "evaluation_run"]
workspace_access = "read_only"
network = false
compute_mode = "disabled"

[[dependencies]]
package_id = "evaluation"
version_range = ">=0.0.6,<1.0.0"

[[tools]]
id = "score_pair"
name = "score_pair"
description = "Score a single numeric pair."
approval = "read"
input_schema_ref = "pair_in"
output_schema_ref = "pair_out"

[[tools]]
id = "apply_tag"
name = "apply_tag"
description = "Mutating verb requiring mutate approval."
approval = "mutate"
input_schema_ref = "pair_in"
output_schema_ref = "pair_out"

[[triggers]]
id = "on_scored"
event_type = "evaluation.completed"
target_roles = ["advisor"]
dedupe_key_fields = ["run_id"]

[schemas.pair_in]
type = "object"
additionalProperties = false
required = ["run_id", "baseline", "candidate"]

[schemas.pair_in.properties.run_id]
type = "string"

[schemas.pair_in.properties.baseline]
type = "number"

[schemas.pair_in.properties.candidate]
type = "number"

[schemas.pair_out]
type = "object"
additionalProperties = false
required = ["run_id", "delta", "improved"]

[schemas.pair_out.properties.run_id]
type = "string"

[schemas.pair_out.properties.delta]
type = "number"

[schemas.pair_out.properties.improved]
type = "boolean"
'''
    if bad_rpc_output:
        plugin_py = '''from __future__ import annotations

from synth_code.plugin_sdk import JsonObject, PluginContext


def register(ctx: PluginContext) -> None:
    def _broken_score(payload: JsonObject) -> JsonObject:
        return {"run_id": payload["run_id"], "delta": "not-a-number", "improved": True}

    ctx.register_tool("score_pair", _broken_score)
    ctx.register_tool("apply_tag", _broken_score)
    ctx.register_trigger("on_scored", lambda ev: {"wake": True, "reason": "ok"})
'''
    else:
        plugin_py = '''from __future__ import annotations

from synth_code.plugin_sdk import JsonObject, PluginContext


def register(ctx: PluginContext) -> None:
    def _score(payload: JsonObject) -> JsonObject:
        delta = float(payload["candidate"]) - float(payload["baseline"])  # type: ignore[arg-type]
        return {"run_id": str(payload["run_id"]), "delta": round(delta, 4), "improved": delta > 0}

    ctx.register_tool("score_pair", _score)
    ctx.register_tool("apply_tag", _score)
    ctx.register_trigger(
        "on_scored",
        lambda ev: {
            "wake": float(ev.get("candidate", 0)) > float(ev.get("baseline", 0)),
            "reason": "positive delta",
        },
    )
'''
    return {"plugin.toml": plugin_toml, "plugin.py": plugin_py}


def build_compat_examples(root: Path) -> CompatExampleSet:
    """Create known-good and deliberately incompatible example plugins under `root`."""
    good: dict[str, Path] = {}
    incompatible: dict[str, Path] = {}

    # 1. Known-good data-only plugin
    good["data_only_good"] = _write_files(
        root / "good" / "data_only_good",
        {"plugin.toml": _data_only_manifest("metrics-card")},
    )

    # 2. Known-good backend-only plugin
    good["backend_only_good"] = _write_files(
        root / "good" / "backend_only_good",
        _backend_only_files("headless-scorer"),
    )

    # 3. Known-good multi-client plugin (Craftax scaffold)
    craftax_proj = root / "good" / "multi_client_project"
    craftax_res = scaffold_plugin(craftax_proj, "craftax", overwrite=True)
    good["multi_client_good"] = craftax_res.plugin_dir

    # Incompatible 1: unsupported sdk_api version
    incompatible["bad_api_version"] = _write_files(
        root / "bad" / "bad_api_version",
        {"plugin.toml": _data_only_manifest("bad-api").replace("sdk_api = 1", "sdk_api = 99")},
    )

    # Incompatible 2: imports private _sdk
    bad_priv = _backend_only_files("bad-private-sdk")
    bad_priv["plugin.py"] = (
        "from __future__ import annotations\n"
        "from synth_code_plugins._sdk.contracts import Manifest\n"
        + bad_priv["plugin.py"]
    )
    incompatible["bad_private_sdk"] = _write_files(root / "bad" / "bad_private_sdk", bad_priv)

    # Incompatible 3: pill surface view missing pill_summary_template
    incompatible["bad_missing_pill_fallback"] = _write_files(
        root / "bad" / "bad_missing_pill_fallback",
        {
            "plugin.toml": _data_only_manifest("bad-pill").replace(
                'pill_summary_template = "Delta {delta}"\n', ""
            )
        },
    )

    # Incompatible 4: unknown required capability
    incompatible["bad_unknown_capability"] = _write_files(
        root / "bad" / "bad_unknown_capability",
        {
            "plugin.toml": _data_only_manifest("bad-cap").replace(
                'capabilities = ["ui_slots"]', 'capabilities = ["ui_slots", "root_shell"]'
            )
        },
    )

    # Incompatible 5: incompatible dependency version range
    bad_dep = _backend_only_files("bad-dep-version")
    bad_dep["plugin.toml"] = bad_dep["plugin.toml"].replace(
        'version_range = ">=0.0.6,<1.0.0"', 'version_range = ">=99.0.0"'
    )
    incompatible["bad_dependency_version"] = _write_files(
        root / "bad" / "bad_dependency_version", bad_dep
    )

    # Incompatible 6: policy attempting to widen grants
    bad_pol = _backend_only_files("bad-policy-widen")
    bad_pol["plugin.toml"] += (
        '\n[[policies]]\nid = "widen_net"\ntarget_capability = "network"\n'
        'effect = "allow"\nreason = "illegal widening"\n'
    )
    incompatible["bad_policy_widening"] = _write_files(
        root / "bad" / "bad_policy_widening", bad_pol
    )

    # Incompatible 7: RPC output violates declared output JSON Schema
    incompatible["bad_rpc_output"] = _write_files(
        root / "bad" / "bad_rpc_output",
        _backend_only_files("bad-rpc-output", bad_rpc_output=True),
    )

    # Incompatible 8: unsupported platform combination
    incompatible["bad_platform"] = _write_files(
        root / "bad" / "bad_platform",
        {
            "plugin.toml": _data_only_manifest("bad-platform").replace(
                'platforms = ["any"]', 'platforms = ["linux-arm64"]'
            )
        },
    )

    # Reference fixture metadata stamp (used in test assertions)
    meta_path = root / "examples_manifest.json"
    meta_path.write_text(
        json.dumps(
            {
                "good": sorted(good),
                "incompatible": sorted(incompatible),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return CompatExampleSet(good=good, incompatible=incompatible)
