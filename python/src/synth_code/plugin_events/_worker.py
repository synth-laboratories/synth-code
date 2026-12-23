"""Apply one page of events to one projection inside the backend sandbox."""

from __future__ import annotations

from pathlib import Path

from ..plugin_runtime.sandbox_child import answer_once
from ..plugin_sdk.bundle import verify_bundle
from ..plugin_sdk.runtime import LocalPluginHost


def _answer(request: dict[str, object]) -> dict[str, object]:
    package = Path(str(request["package_path"]))
    verified = verify_bundle(package, expected_digest=str(request["revision"]))
    host = LocalPluginHost()
    plugin_id = str(request["package"])
    host.load(package, approved_grants=verified.metadata.requested_grants.capabilities)
    try:
        state = host.project(plugin_id, str(request["projection"]), request["state"], request["events"])
        return {"state": state}
    finally:
        host.unload(plugin_id)


if __name__ == "__main__":
    answer_once(_answer)
