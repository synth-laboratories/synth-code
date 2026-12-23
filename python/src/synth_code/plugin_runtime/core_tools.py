"""Verified local read-only SDK tools for the native owner-approved effect host."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, gettempdir
from typing import Any

from synth_code_plugins._sdk.backend_process import invoke_backend

from ..edition import Edition
from ..plugin_sdk.approvals import approves
from ..plugin_sdk.bundle_models import InstalledPackageRecord
from ..plugin_sdk.contracts import (
    ApprovalTier,
    Capability,
    ComputeMode,
    WorkspaceAccess,
)
from .active_packages import (
    Activation,
    ActivePackages,
    read_activation,
    stage_package,
    store_folder,
    unique_keys,
)
from .package_files import PACKAGE_DEPTH_MAX, capture_file

__all__ = ["core_access", "main"]

_MAX_REQUEST = 16 * 1024
_MAX_REPLY = 64 * 1024
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_HEX = re.compile(r"[0-9a-f]{64}")
_SIDECAR = "core-tools.json"
_WORKER = "synth_code.plugin_runtime._core_tool_worker"
_SAFE_SUFFIX = {".csv", ".tsv", ".json", ".txt"}
_PROTECTED_NAME = re.compile(r"credential|secret|token|password|auth|keychain", re.IGNORECASE)
_READ_CAPABILITIES = frozenset({Capability.WORKSPACE_READ})


@dataclass(frozen=True, slots=True)
class _Tool:
    binding: dict[str, Any]
    description: str
    package: Path
    source: bytes | None


class _GrantRevoked(ValueError):
    """A journal-approved binding no longer matches its active installation."""


def main() -> int:
    """Read one bounded frame from a trusted native caller and suppress raw failures."""
    try:
        request = _decode(sys.stdin.buffer.read(_MAX_REQUEST + 1))
        result = _handle(request)
        encoded = _canonical(result)
        if len(encoded) > _MAX_REPLY:
            raise ValueError("reply exceeded its byte budget")
    except _GrantRevoked:
        encoded = b'{"ok":false,"code":"plugin_grant_revoked"}'
    except Exception:  # noqa: BLE001 - the process boundary
        # The supervisor accepts a closed failure frame. Paths and plugin
        # diagnostics can contain private project data, so never return them.
        encoded = b'{"ok":false}'
    sys.stdout.buffer.write(encoded + b"\n")
    return 0


def core_access(workspace: Path, package_id: str, edition: Edition) -> frozenset[str]:
    """What Core gets of a package now: ``tool:<name>``, and ``workspace_read`` where a tool reads a file.

    It asks the rule that serves the tools, so a page that shows this says what a call would find.
    Only the public runtime offers Core a package's tools (`src/mcp_bridge.rs`, `dispatch_plugin`).
    """
    if edition is not Edition.PUBLIC:
        return frozenset()
    try:
        with TemporaryDirectory(prefix="synth-core-access-") as private:
            served = _tools(
                workspace, "access", Path(private).resolve(), package_id=package_id, snapshot=read_activation(workspace)
            )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return frozenset()  # A package that cannot be read is not served either.
    reads = {Capability.WORKSPACE_READ.value} if any(tool.binding["read_scope"] for tool in served) else set()
    return frozenset(reads | {f"tool:{tool.binding['tool']}" for tool in served})


def _decode(data: bytes) -> dict[str, Any]:
    if len(data) > _MAX_REQUEST:
        raise ValueError("request exceeded its byte budget")
    result = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys)
    if not isinstance(result, dict):
        raise TypeError("expected a JSON object")
    return result


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _handle(request: dict[str, Any]) -> dict[str, Any]:
    op = request.get("op")
    common = {"op", "workspace", "run", "role"}
    if request.get("role") != "core" or not _identifier(request.get("run")):
        raise ValueError("expected native Core run")
    workspace_arg = request["workspace"]
    if not isinstance(workspace_arg, str):
        raise TypeError("expected workspace path")
    workspace = Path(workspace_arg)
    if (
        not workspace.is_absolute()
        or workspace.resolve(strict=True) != workspace
        or not workspace.is_dir()
    ):
        raise ValueError("expected canonical workspace")
    _require_isolated_workspace(workspace)
    if op == "discover" and set(request) == common | {"query"}:
        query = request["query"]
        if not isinstance(query, str):
            raise TypeError("expected tool discovery query")
        with TemporaryDirectory(prefix="synth-core-discovery-") as private:
            candidates = _tools(workspace, request["run"], Path(private))
            return {"ok": True, "tools": [
                {**item.binding, "description": item.description}
                for item in candidates if _matches(query, item)
            ]}
    if op != "call" or set(request) != common | {"binding", "arguments"}:
        raise ValueError("unsupported native plugin operation")
    binding, arguments = request["binding"], request["arguments"]
    if (
        not isinstance(binding, dict)
        or set(binding) != {"package", "install_identity", "revision", "tool", "read_scope"}
        or not _identifier(binding["package"])
        or not _identifier(binding["tool"])
        or not isinstance(arguments, dict)
    ):
        raise ValueError("invalid native tool binding")
    with TemporaryDirectory(prefix="synth-core-tool-") as private:
        root = Path(private).resolve()
        snapshot = read_activation(workspace)
        candidates = _tools(workspace, request["run"], root, package_id=binding["package"], snapshot=snapshot)
        matches = [item for item in candidates if item.binding == binding]
        if len(matches) != 1:
            raise _GrantRevoked("approved tool binding no longer matches")
        output = _invoke(matches[0], root, arguments, lambda: _require_activation(workspace, snapshot))
        return {"ok": True, "binding": matches[0].binding, "output": output}


def _require_isolated_workspace(workspace: Path) -> None:
    environment = Path(sys.executable).absolute().parent.parent.resolve()
    base = Path(sys.base_prefix).resolve()
    temporary = Path(gettempdir()).resolve()
    visible = (
        environment, base, Path("/usr"), Path("/System"), Path("/Library/Apple"),
        Path("/bin"), Path("/lib"), Path("/lib64"),
    )
    if temporary.is_relative_to(workspace) or any(
        workspace.is_relative_to(root) or root.is_relative_to(workspace) for root in visible
    ):
        raise ValueError("workspace overlaps a runtime path visible to the sandbox")


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(_NAME.fullmatch(value))


def _matches(query: str, tool: _Tool) -> bool:
    words = set(re.findall(r"[a-z0-9]+", query.casefold()))
    identity_words = set(re.findall(
        r"[a-z0-9]+", f"{tool.binding['package']} {tool.binding['tool']}".casefold()
    ))
    return not words or bool(words.intersection(identity_words))


def _require_activation(workspace: Path, expected: Activation | None) -> None:
    if expected is None or read_activation(workspace) != expected:
        raise _GrantRevoked("active plugin state changed before dispatch")


def _tools(
    workspace: Path, run: str, scratch: Path, *,
    package_id: str | None = None, snapshot: Activation | None = None,
) -> list[_Tool]:
    if package_id is None:
        snapshot = read_activation(workspace)
    if snapshot is None:
        return []
    active = ActivePackages.decode(workspace, snapshot)
    versions = active.versions
    candidate_ids = (package_id,) if package_id is not None else sorted(versions)
    tools: list[_Tool] = []
    for name in candidate_ids:
        if name not in versions:
            continue
        try:
            tools.extend(
                _package_tools(workspace, run, scratch, name, active.records[name], snapshot.incarnation, versions)
            )
        except (ValueError, OSError):
            _require_activation(workspace, snapshot)
            raise
    _require_activation(workspace, snapshot)
    return tools


def _package_tools(
    workspace: Path, run: str, scratch: Path, name: str, record: InstalledPackageRecord,
    incarnation: tuple[int, int, int], installed: dict[str, str],
) -> list[_Tool]:
    if (
        record.plugin_id != name
        or not _identifier(record.version)
        or not _HEX.fullmatch(record.content_digest)
        or not record.executable
        or record.trust_decision is None
        or not approves(record)
        or record.approved_grants != record.trust_decision.approved_capabilities
        or not record.approved_grants <= _READ_CAPABILITIES
    ):
        return []
    try:
        capture_file(workspace, f"{store_folder(record)}/{_SIDECAR}")
    except FileNotFoundError:
        return []
    package = scratch / name
    verified = stage_package(workspace, record, package, installed)
    manifest = verified.manifest
    if (
        manifest is None
        or manifest.id != name
        or manifest.version != record.version
        or manifest.grants.capabilities != record.approved_grants
        or manifest.grants.network
        or manifest.grants.workspace_access not in (WorkspaceAccess.NONE, WorkspaceAccess.READ_ONLY)
        or manifest.grants.compute_mode is not ComputeMode.DISABLED
    ):
        raise ValueError("verified package is outside the read-only SDK profile")
    declaration = json.loads(verified.payload_files[_SIDECAR], object_pairs_hook=unique_keys)
    if (
        not isinstance(declaration, dict)
        or set(declaration) != {"schema", "tools"}
        or declaration["schema"] != "synth-core-tools/v1"
        or not isinstance(declaration["tools"], dict)
        or len(declaration["tools"]) > 16
    ):
        raise ValueError("invalid verified tool scope sidecar")
    contracts = {tool.id: tool for tool in manifest.tools}
    tools = []
    for tool_id, scope in sorted(declaration["tools"].items()):
        tool = contracts[tool_id]
        if (
            not isinstance(scope, dict)
            or set(scope) != {"source_path"}
            or tool.approval is not ApprovalTier.READ
            or tool.compute_exposure not in {"none", "read_only_local"}
        ):
            raise ValueError("invalid read-only tool declaration")
        scoped_path = scope["source_path"]
        if scoped_path is None:
            paths: list[str] = []
            content = None
        else:
            _require_safe_source(scoped_path)
            if Capability.WORKSPACE_READ not in record.approved_grants:
                raise ValueError("package has no owner-approved workspace read capability")
            paths = [scoped_path]
            content = capture_file(workspace, scoped_path)
        identity = {
            "workspace": str(workspace), "run": run, "tool": tool_id,
            "install": record.to_dict(), "scope": paths,
            "activation_incarnation": incarnation,
            "source_sha256": None if content is None else _hash(content),
        }
        binding = {
            "package": name, "install_identity": _hash(_canonical(identity)),
            "revision": record.content_digest, "tool": tool_id, "read_scope": paths,
        }
        tools.append(_Tool(binding, tool.description[:512], package, content))
    return tools


def _require_safe_source(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError("expected a declarative source path")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or path.as_posix() != value
        or not 1 <= len(path.parts) <= PACKAGE_DEPTH_MAX
        or any(not _identifier(part) or _PROTECTED_NAME.search(part) for part in path.parts)
        or path.suffix not in _SAFE_SUFFIX
    ):
        raise ValueError("unapproved source file path")


def _invoke(
    tool: _Tool, root: Path, arguments: dict[str, Any], authorize: Callable[[], None]
) -> dict[str, Any]:
    scope = tool.binding["read_scope"]
    arguments = dict(arguments)
    mounts = [tool.package]
    staged_source = None
    if scope:
        if arguments != {"source_path": scope[0]} or tool.source is None:
            raise ValueError("arguments do not match exact approved source file")
        path = root / "input" / Path(scope[0]).name
        path.parent.mkdir(mode=0o700)
        path.write_bytes(tool.source)
        path.chmod(0o400)
        mounts.append(path.parent)
        staged_source = str(path)
        arguments["source_path"] = staged_source
    elif arguments:
        raise ValueError("unscoped read tools accept no arguments")

    state = root / "state"
    state.mkdir(mode=0o700)
    authorize()
    result = invoke_backend(
        Path(sys.executable), Path(sys.base_prefix), _WORKER, state, frozenset(),
        {
            "package_path": str(tool.package), "package": tool.binding["package"],
            "tool": tool.binding["tool"], "revision": tool.binding["revision"],
            "arguments": arguments,
        },
        timeout=10, read_paths=tuple(mounts), writable_state=False,
    )
    if staged_source is not None and "source_path" in result:
        if result["source_path"] != staged_source:
            raise ValueError("tool returned a different input path")
        result["source_path"] = scope[0]
    if tool.source is not None and "source_sha256" in result and result["source_sha256"] != _hash(tool.source):
        raise ValueError("tool returned a different input revision")
    return result
