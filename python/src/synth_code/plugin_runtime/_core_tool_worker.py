"""Execute one previously verified SDK tool inside the shared backend sandbox."""

from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from ..plugin_sdk.bundle import verify_bundle
from ..plugin_sdk.contracts import ApprovalTier
from ..plugin_sdk.runtime import LocalPluginHost

__all__ = ["main"]

_MAX_FRAME = 16 * 1024


def main() -> None:
    reply = {"version": 1, "error": {"code": "sdk_tool_refused"}}
    try:
        raw = sys.stdin.buffer.read(_MAX_FRAME + 1)
        if len(raw) > _MAX_FRAME:
            raise ValueError("worker input exceeded its byte bound")
        request = json.loads(raw)
        package = Path(request["package_path"])
        verified = verify_bundle(package, expected_digest=request["revision"])
        if verified.metadata.plugin_id != request["package"]:
            raise ValueError("staged package differs from the verified package")
        host = LocalPluginHost()
        with redirect_stdout(sys.stderr):
            host.load(package, approved_grants=verified.metadata.requested_grants.capabilities)
            try:
                receipt = host.invoke_tool(
                    request["package"], request["tool"], request["arguments"],
                    approved_tiers=frozenset({ApprovalTier.READ}),
                )
                reply = {"version": 1, "result": dict(receipt.output)}
            finally:
                host.unload(request["package"])
        encoded = json.dumps(reply, allow_nan=False)
    except Exception:
        encoded = '{"version":1,"error":{"code":"sdk_tool_refused"}}'
    sys.stdout.write(encoded + "\n")


if __name__ == "__main__":
    main()
