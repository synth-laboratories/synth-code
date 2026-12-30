"""Answer one service call inside the backend sandbox."""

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
        receipt = host.call_service(plugin_id, str(request["service"]), str(request["method"]), request["payload"])
        return dict(receipt.output)
    finally:
        host.unload(plugin_id)


if __name__ == "__main__":
    answer_once(_answer)
