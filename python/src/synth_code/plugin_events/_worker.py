"""Apply one page of events to one projection inside the backend sandbox."""

from __future__ import annotations

from pathlib import Path

from ..plugin_runtime.sandbox_child import answer_once
from ..plugin_sdk.bundle import verify_bundle
from ..plugin_sdk.runtime import LocalPluginHost


def _answer(request: dict[str, object]) -> dict[str, object]:
    package = Path(str(request["package_path"]))
    verified = verify_bundle(package, expected_digest=str(request["revision"]))
    plugin_id = verified.metadata.plugin_id
    if plugin_id != request["package"]:
        raise ValueError("staged package differs from the requested package")
    host = LocalPluginHost()
    host.load(package, approved_grants=verified.metadata.requested_grants.capabilities)
    try:
        if "trigger" in request:
            message = request["message"]
            manifest = host.get_manifest(plugin_id)
            triggers = [item for item in manifest.triggers if item.event_type == message["name"]]
            if (
                len(triggers) != 1
                or triggers[0].id != request["trigger"]
                or tuple(triggers[0].target_roles) != (request["role"],)
            ):
                raise ValueError("unexpected trigger")
            (delivery,) = host.dispatch_event(message["name"], message, dedupe_key=request["operation"])
            return {"status": delivery.status}
        state = host.project(plugin_id, str(request["projection"]), request["state"], request["events"])
        return {"state": state}
    finally:
        host.unload(plugin_id)


if __name__ == "__main__":
    answer_once(_answer)
