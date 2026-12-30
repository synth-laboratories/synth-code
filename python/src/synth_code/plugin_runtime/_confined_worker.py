"""One SDK callback per OS sandbox. The caller owns validation and all external effects."""

from __future__ import annotations

from pathlib import Path

from ..plugin_sdk.contracts import Capability
from ..plugin_sdk.manifest import load_plugin_manifest
from ..plugin_sdk.runtime import LocalPluginHost, compute_plugin_tree_digest
from .sandbox_child import answer_once

__all__ = ("answer",)


def answer(request: dict) -> dict:
    package = Path(request["package"])
    digest = request["revision"]
    if compute_plugin_tree_digest(package) != digest:
        raise ValueError("different package")
    if load_plugin_manifest(package).id != request["id"]:
        raise ValueError("unexpected package identity")
    host = LocalPluginHost()
    receipt = host.load(
        package,
        approved_grants=frozenset(Capability(value) for value in request["grants"]),
        settings_override=request["settings"],
    )
    try:
        if receipt.revision_digest != digest or receipt.plugin_id != request["id"]:
            raise ValueError("unexpected revision")
        context = host._active[receipt.plugin_id].ctx
        tables = {
            "tools": context.tools,
            "triggers": context.triggers,
            "evaluators": context.evaluators,
            "services": context.services,
            "projections": context.projections,
        }
        family = request["family"]
        if family == "registration":
            return {**{key: list(table) for key, table in tables.items()}, "cleanups": len(context.cleanups)}
        key = tuple(request["key"]) if family == "services" else request["key"]
        return {"value": tables[family][key](request["payload"])}
    finally:
        host.unload(receipt.plugin_id)


if __name__ == "__main__":
    answer_once(answer)
