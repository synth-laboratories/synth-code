"""One call into a package's service, in the plugin sandbox, with nothing of the host's in reach.

The provider adapter holds the owner's sign-in, so package code never runs in it. The child sees
the interpreter, the staged package and the request: no home folder, no environment, no workspace.
Only a model package whose owner approved the network gets one, and it still gets no credential.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend
from synth_code_plugins._sdk.contracts import Permission

from ..limits import LIMITS
from ..plugin_sdk.contracts import JsonObject
from .contracts import StepInterface, StepServiceCode, StepServiceRefused

__all__ = ("ServiceEntry", "call_service")

_WORKER = "synth_code.step_services._worker"
_SECONDS: dict[StepInterface, float] = {
    StepInterface.PROMPT: LIMITS.step_service_seconds,
    StepInterface.TOOLS: LIMITS.step_service_seconds,
    StepInterface.LOOP: LIMITS.step_service_seconds,
    StepInterface.MODEL: LIMITS.step_model_service_seconds,
}
_CODES: dict[str, StepServiceCode] = {
    "plugin_sandbox_unavailable": StepServiceCode.SANDBOX_REFUSED,
    "plugin_backend_timeout": StepServiceCode.TIMED_OUT,
    "plugin_request_invalid": StepServiceCode.REQUEST_TOO_LARGE,
    "plugin_output_invalid": StepServiceCode.ANSWER_INVALID,
    "plugin_backend_failed": StepServiceCode.FAILED,
    "plugin_backend_refused": StepServiceCode.FAILED,
}


@dataclass(frozen=True, slots=True)
class ServiceEntry:
    """A staged, verified package and the one method of it that serves an interface."""

    interface: StepInterface
    package: str
    version: str
    revision: str
    service: str
    folder: Path
    network: bool


def call_service(entry: ServiceEntry, payload: JsonObject, state: Path) -> JsonObject:
    permissions = {Permission.NETWORK} if entry.network else set()
    try:
        return invoke_backend(
            Path(sys.executable), Path(sys.base_prefix), _WORKER, state, frozenset(permissions),
            {
                "package_path": str(entry.folder), "package": entry.package, "revision": entry.revision,
                "service": entry.service, "method": entry.interface.method, "payload": payload,
            },
            timeout=_SECONDS[entry.interface], read_paths=(entry.folder,), writable_state=False,
        )
    except BackendRefused as refusal:
        code = _CODES.get(refusal.code)
        if code is None:
            raise
        raise StepServiceRefused(code, entry.interface, (entry.package,), refusal.cause) from refusal
