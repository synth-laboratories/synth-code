"""Passive readiness and reviewed local execution intent (SUB-866).

Opening a project has no execution path here. Authorization produces a snapshot
of reviewed inputs for a confined worker. Only a worker with a durable
dispatch journal and enforced isolation may consume that snapshot.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from . import notebook_runtime
from .credential_files import project_credential
from .limits import LIMITS

__all__ = (
    "TIMEOUT_SECONDS_MAX",
    "ExecutionRequest",
    "InputPin",
    "OwnerGrant",
    "Permission",
    "PolicyError",
    "Refusal",
    "ReviewedInputs",
    "RuntimeReadiness",
    "RuntimeState",
    "Tool",
    "authorize_dispatch",
    "changed_inputs",
    "discover_runtime",
    "passive_runtime",
    "pin_input",
)

_INPUT_COUNT_MAX = LIMITS.notebook_policy_input_count_max
_INPUT_BYTES_MAX = LIMITS.notebook_policy_input_bytes_max
_TOTAL_INPUT_BYTES_MAX = LIMITS.notebook_policy_total_input_bytes_max
TIMEOUT_SECONDS_MAX = LIMITS.notebook_policy_timeout_seconds_max
_OUTPUT_BYTES_MAX = LIMITS.notebook_policy_output_bytes_max
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Tool(StrEnum):
    PYTHON = "python"
    TEX = "tex"
    LEAN = "lean"
    AGENT = "agent"


class Permission(StrEnum):
    READ = "read"
    EDIT = "edit"
    EXECUTE = "execute"
    MODEL = "model"


class RuntimeState(StrEnum):
    MISSING = "missing"
    UNVERIFIED = "unverified"
    INCOMPATIBLE = "incompatible"
    AVAILABLE = "available"


class Refusal(StrEnum):
    INVALID_REQUEST = "invalid_request"
    UNAPPROVED = "unapproved"
    REVOKED = "revoked"
    STALE = "stale"
    INPUT_UNAVAILABLE = "input_unavailable"
    INPUT_LIMIT = "input_limit"
    ISOLATION_UNAVAILABLE = "isolation_unavailable"


class PolicyError(ValueError):
    def __init__(self, code: Refusal, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class RuntimeReadiness:
    tool: Tool
    state: RuntimeState
    executable: Path | None
    observed_version: str | None
    required_version: str


def _overlaps_project(candidate: Path, project_root: Path | None) -> bool:
    if project_root is None or not project_root.is_absolute():
        return False
    roots = [project_root]
    try:
        resolved_root = project_root.resolve()
        if resolved_root != project_root:
            roots.append(resolved_root)
    except OSError:
        pass
    targets = [candidate]
    try:
        resolved_candidate = candidate.resolve(strict=True)
        if resolved_candidate != candidate:
            targets.append(resolved_candidate)
    except OSError:
        pass
    return any(t.is_relative_to(r) or r.is_relative_to(t) for t in targets for r in roots)


def _discover_passive_target(
    tool: Tool,
    *,
    owner: Path | None,
    project_root: Path | None,
    env: Mapping[str, str] | None,
    home: Path | None,
) -> tuple[Path | None, bool]:
    forbidden = tuple(p for p in (project_root,) if p is not None)
    try:
        if tool == Tool.PYTHON:
            runtime = notebook_runtime.resolve_python(
                env=env,
                home=home,
                project_root=project_root,
                owner=owner,
                allow_probe=False,
            )
            return runtime.executable, False
        if tool == Tool.LEAN:
            lean = notebook_runtime.resolve_lean(
                owner=owner, env=env, home=home, forbidden_roots=forbidden
            )
            return lean.executable, False
        if tool == Tool.TEX:
            tex = notebook_runtime.resolve_tex(
                owner=owner, env=env, home=home, forbidden_roots=forbidden
            )
            return tex.tools.get("pdflatex"), False
        if tool == Tool.AGENT:
            model = notebook_runtime.resolve_model(
                owner=owner, env=env, home=home, forbidden_roots=forbidden
            )
            return (model.path if model.available else None), True
    except notebook_runtime.RuntimeConfigError:
        return None, tool == Tool.AGENT
    return None, False


def passive_runtime(
    tool: Tool,
    executable: Path | None = None,
    *,
    observed_version: str | None,
    required_version: str,
    owner: Path | None = None,
    project_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    discover: bool = False,
) -> RuntimeReadiness:
    """Use a previously obtained version receipt. Never invoke the executable.

    When ``executable`` is omitted and discovery context (``discover=True``,
    ``owner``, or ``env``) is supplied, consults ``notebook_runtime`` passively
    so unpinned environments still resolve owner-configured or host toolchains
    outside any project folder.
    """
    is_model_dir = False
    resolved_target = executable
    if resolved_target is None and (discover or owner is not None or env is not None):
        resolved_target, is_model_dir = _discover_passive_target(
            tool, owner=owner, project_root=project_root, env=env, home=home
        )
    elif tool == Tool.AGENT and resolved_target is not None and resolved_target.is_dir():
        is_model_dir = True

    if resolved_target is None or not resolved_target.is_absolute() or _overlaps_project(
        resolved_target, project_root
    ):
        state = RuntimeState.MISSING
    elif is_model_dir:
        if not resolved_target.is_dir():
            state = RuntimeState.MISSING
        elif observed_version is None:
            state = RuntimeState.UNVERIFIED
        elif observed_version != required_version:
            state = RuntimeState.INCOMPATIBLE
        else:
            state = RuntimeState.AVAILABLE
    elif not resolved_target.is_file() or not os.access(resolved_target, os.X_OK):
        state = RuntimeState.MISSING
    elif observed_version is None:
        state = RuntimeState.UNVERIFIED
    elif observed_version != required_version:
        state = RuntimeState.INCOMPATIBLE
    else:
        state = RuntimeState.AVAILABLE
    return RuntimeReadiness(tool, state, resolved_target, observed_version, required_version)


def discover_runtime(
    tool: Tool,
    *,
    owner: Path | None = None,
    project_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    observed_version: str | None = None,
    required_version: str = "",
) -> RuntimeReadiness:
    """Passively resolve runtime readiness via ``notebook_runtime`` without execution."""
    return passive_runtime(
        tool,
        None,
        observed_version=observed_version,
        required_version=required_version,
        owner=owner,
        project_root=project_root,
        env=env,
        home=home,
        discover=True,
    )


def _is_sha256(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


@dataclass(frozen=True, slots=True)
class InputPin:
    relative_path: str
    sha256: str

    def __post_init__(self) -> None:
        _path_parts(self.relative_path)
        if not _is_sha256(self.sha256):
            raise PolicyError(Refusal.INVALID_REQUEST, "invalid input digest")


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    project_id: str
    revision: str
    action_id: str
    tool: Tool
    target: str
    inputs: tuple[InputPin, ...]
    working_directory: str
    timeout_seconds: int
    output_bytes_max: int
    # Absent for the bundled interpreter, whose requests keep their original digest.
    environment_digest: str | None = None

    def __post_init__(self) -> None:
        if self.environment_digest is not None and not _is_sha256(self.environment_digest):
            raise PolicyError(Refusal.INVALID_REQUEST, "invalid environment digest")
        if not self.project_id or not self.revision or not self.action_id:
            raise PolicyError(Refusal.INVALID_REQUEST, "project, revision and action are required")
        if not isinstance(self.tool, Tool):
            raise PolicyError(Refusal.INVALID_REQUEST, "unknown tool")
        _path_parts(self.target)
        _path_parts(self.working_directory, root_allowed=True)
        if not isinstance(self.inputs, tuple) or not 1 <= len(self.inputs) <= _INPUT_COUNT_MAX:
            raise PolicyError(Refusal.INVALID_REQUEST, "input count outside supported limits")
        paths = {pin.relative_path for pin in self.inputs}
        if len(paths) != len(self.inputs) or self.target not in paths:
            raise PolicyError(Refusal.INVALID_REQUEST, "target must be pinned and inputs unique")
        if (
            type(self.timeout_seconds) is not int
            or not 1 <= self.timeout_seconds <= TIMEOUT_SECONDS_MAX
        ):
            raise PolicyError(Refusal.INVALID_REQUEST, "time limit outside supported bounds")
        if (
            type(self.output_bytes_max) is not int
            or not 1 <= self.output_bytes_max <= _OUTPUT_BYTES_MAX
        ):
            raise PolicyError(Refusal.INVALID_REQUEST, "output limit outside supported bounds")

    @property
    def digest(self) -> str:
        body = {
            "project": self.project_id,
            "revision": self.revision,
            "action": self.action_id,
            "tool": str(self.tool),
            "target": self.target,
            "inputs": [[p.relative_path, p.sha256] for p in self.inputs],
            "working_directory": self.working_directory,
            "timeout_seconds": self.timeout_seconds,
            "output_bytes_max": self.output_bytes_max,
        }
        if self.environment_digest is not None:
            body["environment"] = self.environment_digest
        data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class OwnerGrant:
    """Trusted local owner decision supplied by the approval store, never a project field."""

    request_digest: str
    project_root: Path
    permissions: frozenset[Permission]
    revoked: bool = False


@dataclass(frozen=True, slots=True)
class ReviewedInputs:
    request: ExecutionRequest
    contents: tuple[tuple[InputPin, bytes], ...]

    def require_confined_worker(self) -> None:
        """Raw snapshots cannot launch work without the owner-side dispatch path."""
        raise PolicyError(Refusal.ISOLATION_UNAVAILABLE, "owner-side confined dispatch required")


def pin_input(root: Path, relative_path: str) -> InputPin:
    contents = _read_input(root, relative_path)
    return InputPin(relative_path, hashlib.sha256(contents).hexdigest())


def changed_inputs(root: Path, pins: Sequence[Mapping[str, str]]) -> tuple[str, ...]:
    """The recorded inputs that are gone or no longer what they were."""
    changed = []
    for pin in pins:
        path = pin["relative_path"]
        try:
            same = pin_input(root, path).sha256 == pin["sha256"]
        except ValueError:
            same = False
        if not same:
            changed.append(path)
    return tuple(changed)


def authorize_dispatch(
    request: ExecutionRequest,
    grant: OwnerGrant | None,
    *,
    current_project_id: str,
    current_revision: str,
    root: Path,
) -> ReviewedInputs:
    """Revalidate a local approval and retain exact input bytes for confined staging.

    Dispatch adapters must recheck the durable owner decision before consumption
    and deduplicate action_id across reconnects.
    """
    if grant is None:
        raise PolicyError(Refusal.UNAPPROVED, "explicit owner approval required")
    if grant.revoked:
        raise PolicyError(Refusal.REVOKED, "owner approval revoked")
    if current_project_id != request.project_id:
        raise PolicyError(Refusal.STALE, "project changed since approval")
    if grant.request_digest != request.digest or current_revision != request.revision:
        raise PolicyError(Refusal.STALE, "request changed since approval")
    if not root.is_absolute() or root != grant.project_root:
        raise PolicyError(Refusal.UNAPPROVED, "project root differs from approved root")
    required = {Permission.READ, Permission.EXECUTE}
    if request.tool == Tool.AGENT:
        required.add(Permission.MODEL)
    if not required.issubset(grant.permissions):
        raise PolicyError(Refusal.UNAPPROVED, "required permissions missing")

    directory = _directory_descriptor(
        root, _path_parts(request.working_directory, root_allowed=True)
    )
    os.close(directory)
    contents = []
    total_bytes = 0
    for pin in request.inputs:
        data = _read_input(root, pin.relative_path)
        total_bytes += len(data)
        if total_bytes > _TOTAL_INPUT_BYTES_MAX:
            raise PolicyError(Refusal.INPUT_LIMIT, "combined input size exceeds limit")
        if hashlib.sha256(data).hexdigest() != pin.sha256:
            raise PolicyError(Refusal.STALE, f"input changed since approval: {pin.relative_path}")
        contents.append((pin, data))
    return ReviewedInputs(request, tuple(contents))


def _path_parts(path: str, *, root_allowed: bool = False) -> tuple[str, ...]:
    if path == "." and root_allowed:
        return ()
    parts = path.split("/")
    if (
        not path
        or not PurePosixPath(path).is_relative_to(".")
        or "\\" in path
        or "\x00" in path
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise PolicyError(Refusal.INVALID_REQUEST, "expected canonical project-relative path")
    return tuple(parts)


def _directory_descriptor(root: Path, parts: tuple[str, ...]) -> int:
    # Every component, including the approved root, must remain a real directory.
    try:
        if not root.is_absolute() or ".." in root.parts:
            raise PolicyError(Refusal.INVALID_REQUEST, "expected absolute canonical project root")
        descriptor = os.open(root.anchor, _DIRECTORY_FLAGS)
        try:
            for part in (*root.parts[1:], *parts):
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
        except OSError:
            os.close(descriptor)
            raise
        return descriptor
    except OSError as exc:
        raise PolicyError(
            Refusal.INPUT_UNAVAILABLE, "directory unavailable or outside project"
        ) from exc


def _read_input(root: Path, relative_path: str) -> bytes:
    parts = _path_parts(relative_path)
    if project_credential(root, relative_path) is not None:
        raise PolicyError(Refusal.INPUT_UNAVAILABLE, "a notebook never reads a credential file")
    directory = _directory_descriptor(root, parts[:-1])
    try:
        # O_NONBLOCK prevents a malicious FIFO from hanging passive inspection.
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise PolicyError(
                    Refusal.INPUT_UNAVAILABLE, "expected regular file without hard links"
                )
            if metadata.st_size > _INPUT_BYTES_MAX:
                raise PolicyError(Refusal.INPUT_LIMIT, "input size exceeds limit")
            with os.fdopen(os.dup(descriptor), "rb") as stream:
                data = stream.read(_INPUT_BYTES_MAX + 1)
            if len(data) > _INPUT_BYTES_MAX:
                raise PolicyError(Refusal.INPUT_LIMIT, "input size exceeds limit")
            return data
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise PolicyError(
            Refusal.INPUT_UNAVAILABLE, "input unavailable or outside project"
        ) from exc
    finally:
        os.close(directory)
