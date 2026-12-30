"""Read-only SDK operations for IsolationGuard. Package code runs only in the OS worker."""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from synth_code_plugins._sdk.backend_process import invoke_backend

from ..limits import LIMITS
from ..plugin_sdk.contracts import ApprovalTier, Capability, SdkErrorCode
from ..plugin_sdk.job_contracts import check_tool_limits
from ..plugin_sdk.schemas import SchemaCatalog
from ._permission_contracts import DispatchRequest
from .confined import _WORKER, _snapshot, _stage

__all__ = ("ToolOperation", "run_read_tool")


@dataclass(frozen=True, slots=True)
class ToolOperation:
    """Immutable request data. The host registration owns package location and interpreter."""

    tool: str
    payload_json: str

    def __post_init__(self) -> None:
        if type(self.tool) is not str or not 1 <= len(self.tool) <= 128:
            raise ValueError("expected tool id")
        if (
            type(self.payload_json) is not str
            or len(self.payload_json.encode()) > LIMITS.backend_process_bytes_max
        ):
            raise ValueError("expected bounded JSON")


def _copy_input(path: Path, root: Path) -> Path:
    """Walk a canonical absolute path with no link traversal, including its parents."""
    if not path.is_absolute() or path != path.resolve(strict=True) or not path.name:
        raise ValueError("expected a canonical input file")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open("/", flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("unsafe input file")
        data = stream.read(LIMITS.backend_process_bytes_max + 1)
    if len(data) > LIMITS.backend_process_bytes_max:
        raise ValueError("oversized input")
    target = root / "input" / path.name
    target.parent.mkdir(mode=0o700)
    with target.open("xb") as staged:
        os.fchmod(staged.fileno(), 0o400)
        staged.write(data)
    return target


def run_read_tool(
    request: DispatchRequest,
    operation: ToolOperation,
    package: Path,
    *,
    current: Callable[[], bool],
    python: Path,
) -> dict:
    """Only the exact approved read may enter a networkless, stateless SDK worker."""
    if (
        type(operation) is not ToolOperation
        or operation.tool != request.tool_name
        or request.action not in {"tool.invoke", "read", "trigger.run"}
        or len(request.read_paths) > 1
        or request.network_hosts
        or request.write_paths
        or request.secret_refs
        or request.requested_compute is not None
        or request.message_recipient is not None
    ):
        raise ValueError("unsupported operation")
    payload = json.loads(operation.payload_json)
    if type(payload) is not dict:
        raise ValueError("expected object")
    grants = {Capability.UI_SLOTS}
    if request.read_paths:
        grants.add(Capability.WORKSPACE_READ)
    snapshot = _snapshot(package, request.package_revision, frozenset(grants), None, installed=True)
    manifest = snapshot.manifest
    tool = next((item for item in manifest.tools if item.id == operation.tool), None)
    if manifest.id != request.package_id or tool is None or tool.approval is not ApprovalTier.READ:
        raise ValueError("unapproved tool")
    schemas = SchemaCatalog(manifest.id, manifest.schemas)
    payload, _ = schemas.validate_object(
        tool.input_schema_ref, tool.id, payload, error_code=SdkErrorCode.INPUT_INVALID
    )
    check_tool_limits(manifest, snapshot.approved_grants, tool, payload)
    with TemporaryDirectory(prefix="isolated-read-") as private:
        root = Path(private).resolve()
        folder = root / "package"
        folder.mkdir(mode=0o700)
        _stage(folder, snapshot.file_backup)
        reads = [folder]
        if request.read_paths:
            source = request.read_paths[0]
            if (
                Capability.WORKSPACE_READ not in snapshot.approved_grants
                or payload.get("source_path") != source
            ):
                raise ValueError("unbound input")
            staged = _copy_input(Path(source), root)
            reads.append(staged)
            payload = {**payload, "source_path": str(staged)}
        body = {
            "id": manifest.id,
            "package": str(folder),
            "revision": snapshot.revision_digest,
            "grants": sorted(grant.value for grant in snapshot.approved_grants),
            "settings": snapshot.settings,
            "family": "tools",
            "key": tool.id,
            "payload": payload,
        }
        if not current():
            raise PermissionError("grant changed")
        result = invoke_backend(
            python,
            Path(sys.base_prefix),
            _WORKER,
            root / "state",
            frozenset(),
            body,
            timeout=LIMITS.plugin_event_page_seconds,
            read_paths=tuple(reads),
            writable_state=False,
        )
        if type(result) is not dict or set(result) != {"value"}:
            raise ValueError("invalid worker response")
        output, _ = schemas.validate_object(
            tool.output_schema_ref, tool.id, result["value"], error_code=SdkErrorCode.OUTPUT_INVALID
        )
        if request.read_paths and "source_path" in output:
            if output["source_path"] != str(staged):
                raise ValueError("unexpected input attribution")
            output["source_path"] = source
        return output
