"""Verified local read-only SDK tools for the native owner-approved effect host."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, gettempdir
from typing import Any, Callable, Iterator

from synth_code_plugins._sdk.backend_process import invoke_backend

from ..plugin_sdk.bundle import verify_bundle
from ..plugin_sdk.bundle_models import InstalledPackageRecord
from ..plugin_sdk.contracts import ApprovalTier, Capability, ComputeMode, WorkspaceAccess

__all__ = ["main"]

_MAX_REQUEST = 16 * 1024
_MAX_REPLY = 64 * 1024
_MAX_FILE = 256 * 1024
_MAX_PACKAGE_BYTES = 2 * 1024 * 1024
_MAX_PACKAGE_ENTRIES = 128
_MAX_PACKAGES = 32
_MAX_PACKAGE_DEPTH = 8
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_HEX = re.compile(r"[0-9a-f]{64}")
_FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}")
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
    except Exception:
        # The supervisor accepts a closed failure frame. Paths and plugin
        # diagnostics can contain private project data, so never return them.
        encoded = b'{"ok":false}'
    sys.stdout.buffer.write(encoded + b"\n")
    return 0


def _decode(data: bytes) -> dict[str, Any]:
    if len(data) > _MAX_REQUEST:
        raise ValueError("request exceeded its byte budget")
    result = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(result, dict):
        raise TypeError("expected a JSON object")
    return result


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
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
        snapshot = _activation(workspace)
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


@dataclass(frozen=True, slots=True)
class _Activation:
    store: bytes
    config: bytes
    incarnation: tuple[int, int, int]


def _activation(workspace: Path) -> _Activation | None:
    try:
        store = _file(workspace, ".synth/plugins/state.json")
        with _directory(workspace, (".synth",)) as directory:
            config, revision = _capture_at(directory, "plugins.toml")
    except FileNotFoundError:
        return None
    return _Activation(store, config, (revision.st_dev, revision.st_ino, revision.st_ctime_ns))


def _require_activation(workspace: Path, expected: _Activation | None) -> None:
    if expected is None or _activation(workspace) != expected:
        raise _GrantRevoked("active plugin state changed before dispatch")


def _tools(
    workspace: Path, run: str, scratch: Path, *,
    package_id: str | None = None, snapshot: _Activation | None = None,
) -> list[_Tool]:
    if package_id is None:
        snapshot = _activation(workspace)
    if snapshot is None:
        return []
    state = json.loads(snapshot.store, object_pairs_hook=_unique)
    config = tomllib.loads(snapshot.config.decode("utf-8"))
    if state["schema"] != "synth-plugin-store/v1" or not isinstance(state["active"], dict):
        raise ValueError("invalid local package activation state")
    active = state["active"]
    if len(active) > _MAX_PACKAGES:
        raise ValueError("active package count exceeded its bound")
    candidate_ids = (package_id,) if package_id is not None else sorted(active)
    tools: list[_Tool] = []
    for name in candidate_ids:
        if not _identifier(name) or name not in active:
            continue
        if config.get(name, {}).get("enabled") is not True:
            continue
        raw = active[name]
        if not isinstance(raw, dict) or raw.get("executable") is not True:
            continue
        trust = raw.get("trust_decision")
        if not isinstance(trust, dict) or trust.get("approved") is not True:
            continue
        record = InstalledPackageRecord.from_dict(raw)
        try:
            tools.extend(_package_tools(workspace, run, scratch, name, record, snapshot.incarnation))
        except (ValueError, OSError):
            _require_activation(workspace, snapshot)
            raise
    _require_activation(workspace, snapshot)
    return tools


def _package_tools(
    workspace: Path, run: str, scratch: Path, name: str, record: InstalledPackageRecord,
    incarnation: tuple[int, int, int],
) -> list[_Tool]:
    if (
        record.plugin_id != name
        or not _identifier(record.version)
        or not _HEX.fullmatch(record.content_digest)
        or not record.executable
        or record.trust_decision is None
        or not record.trust_decision.approved
        or record.trust_decision.expected_digest != record.content_digest
        or record.approved_grants != record.trust_decision.approved_capabilities
        or not record.approved_grants <= _READ_CAPABILITIES
    ):
        return []
    relative = f".synth/plugins/versions/{name}/{record.version}-{record.content_digest[:12]}"
    if Path(record.install_dir) != workspace / relative:
        raise ValueError("installed package path differs from its store identity")
    try:
        _file(workspace, f"{relative}/{_SIDECAR}")
    except FileNotFoundError:
        return []
    package = scratch / name
    package.mkdir(mode=0o700)
    with _directory(workspace, PurePosixPath(relative).parts) as source_fd:
        _copy_package(source_fd, package, [0, 0])
    verified = verify_bundle(package, expected_digest=record.content_digest)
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
    declaration = json.loads(verified.payload_files[_SIDECAR], object_pairs_hook=_unique)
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
            content = _file(workspace, scoped_path)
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
        or not 1 <= len(path.parts) <= _MAX_PACKAGE_DEPTH
        or any(not _identifier(part) or _PROTECTED_NAME.search(part) for part in path.parts)
        or path.suffix not in _SAFE_SUFFIX
    ):
        raise ValueError("unapproved source file path")


@contextmanager
def _directory(root: Path, parts: tuple[str, ...]) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _file(root: Path, relative: str) -> bytes:
    parts = PurePosixPath(relative).parts
    with _directory(root, parts[:-1]) as fd:
        return _read_at(fd, parts[-1])


def _read_at(parent: int, name: str) -> bytes:
    content, _ = _capture_at(parent, name)
    return content


def _capture_at(parent: int, name: str) -> tuple[bytes, os.stat_result]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > _MAX_FILE:
            raise ValueError("expected one bounded regular file")
        data = stream.read(_MAX_FILE + 1)
        after = os.fstat(stream.fileno())
    if len(data) != before.st_size or (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
        after.st_mtime_ns, after.st_ctime_ns, after.st_size
    ):
        raise ValueError("file changed while capturing tool inputs")
    return data, after


def _copy_package(source: int, target: Path, budget: list[int], depth: int = 0) -> None:
    if depth > _MAX_PACKAGE_DEPTH:
        raise ValueError("plugin package exceeds directory depth")
    with os.scandir(source) as entries:
        for entry in entries:
            budget[0] += 1
            if budget[0] > _MAX_PACKAGE_ENTRIES or not _FILE_NAME.fullmatch(entry.name):
                raise ValueError("plugin package exceeds entry limit or contains an unsafe name")
            destination = target / entry.name
            if entry.name == "__pycache__" and entry.is_dir(follow_symlinks=False):
                continue
            if entry.is_dir(follow_symlinks=False):
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                child = os.open(entry.name, flags, dir_fd=source)
                try:
                    destination.mkdir(mode=0o700)
                    _copy_package(child, destination, budget, depth + 1)
                finally:
                    os.close(child)
            else:
                data = _read_at(source, entry.name)
                budget[1] += len(data)
                if budget[1] > _MAX_PACKAGE_BYTES:
                    raise ValueError("plugin package exceeds byte budget")
                destination.write_bytes(data)
                destination.chmod(0o400)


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
    if tool.source is not None and "source_sha256" in result:
        if result["source_sha256"] != _hash(tool.source):
            raise ValueError("tool returned a different input revision")
    return result
