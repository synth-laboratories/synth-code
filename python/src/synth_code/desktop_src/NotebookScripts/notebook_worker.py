"""Persistent owner-only stdio JSON-lines worker for the private Mac notebook."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import signal
import sqlite3
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
_PYTHON_DIR = str(_ROOT / "python")
if _PYTHON_DIR not in sys.path:
    sys.path.insert(0, _PYTHON_DIR)

from synth_code.notebook_outline import OutlineError
from synth_code.notebook_project import ProjectError, _loads_strict_json
from synth_code.notebook_refusal_frame import refusal_body, system_code
from synth_code.notebook_studio import respond as studio_respond
from synth_code.notebook_transport import offline

__all__ = ("dispatch", "handle_line", "main")

_STUDIO_REQUEST_BYTES_MAX = 8 * 1024 * 1024
_STUDIO_REPLY_BYTES_MAX = 48 * 1024 * 1024
_OUTLINE_REQUEST_BYTES_MAX = 1_048_576
_OUTLINE_REPLY_BYTES_MAX = 20 * 1024 * 1024
_LINE_BYTES_MAX = _STUDIO_REQUEST_BYTES_MAX + 65_536
_ENVELOPE_KEYS = frozenset({"id", "kind", "project", "request"})
_INVENTORY_ACTIONS = frozenset({
    "project/open", "project/overview", "project/create", "project/initialize", "project/example",
})
_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_DESKTOP_MODULE: ModuleType | None = None


def _desktop_module() -> ModuleType:
    global _DESKTOP_MODULE
    if _DESKTOP_MODULE is None:
        desktop_path = _ROOT / "scripts" / "notebook_desktop.py"
        if desktop_path.is_symlink() or not desktop_path.is_file():
            raise RuntimeError("missing_desktop_module")
        spec = importlib.util.spec_from_file_location("_synth_notebook_desktop", desktop_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("invalid_desktop_module")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _DESKTOP_MODULE = module
    return _DESKTOP_MODULE


def _validate_owner(owner: Path) -> None:
    if not owner.is_absolute():
        raise ValueError("unsafe_owner")
    try:
        resolved = owner.resolve(strict=True)
        info = owner.lstat()
    except OSError as exc:
        raise ValueError("unsafe_owner") from exc
    if (
        resolved != owner
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("unsafe_owner")


def _encode_frame(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"


def _error_envelope(
    request_id: str | None, code: str, *, detail: str | None = None
) -> dict[str, Any]:
    envelope: dict[str, Any] = {"id": request_id, "ok": False, "error": code}
    if detail is not None:
        envelope["detail"] = detail
    return envelope


def _check_outline_project(project_path: str, owner: Path) -> Path:
    if not project_path.startswith("/"):
        raise ValueError("wrong_project")
    root = Path(project_path)
    if not root.is_absolute():
        raise ValueError("wrong_project")
    resolved = root.resolve(strict=False)
    if owner.is_relative_to(resolved) or resolved.is_relative_to(owner):
        raise ValueError("owner_project_overlap")
    return root


def dispatch(
    kind: str, project_path: str, request: dict[str, Any], owner: Path,
    *, inventory_progress: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, Any], int]:
    """Dispatch a single studio or outline request in-process under owner isolation."""
    if not isinstance(project_path, str) or not project_path.startswith("/"):
        raise ValueError("invalid_project_path")
    if not isinstance(request, dict):
        raise TypeError("invalid_request")
    if kind == "studio":
        encoded_req = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(encoded_req) > _STUDIO_REQUEST_BYTES_MAX:
            raise ValueError("request_too_large")
        result = studio_respond(
            Path(project_path), owner, request, assets=_ROOT / "tests" / "fixtures",
            inventory_progress=inventory_progress,
        )
        return result, _STUDIO_REPLY_BYTES_MAX
    if kind == "outline":
        encoded_req = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(encoded_req) > _OUTLINE_REQUEST_BYTES_MAX:
            raise ValueError("request_too_large")
        root = _check_outline_project(project_path, owner)
        desktop = _desktop_module()
        result = desktop.respond(request, root, owner)
        return result, _OUTLINE_REPLY_BYTES_MAX
    raise ValueError("invalid_dispatch_kind")


def handle_line(raw: bytes, owner: Path, *, emit: Callable[[bytes], object] | None = None) -> bytes:
    """Return exactly one terminal reply. Only an opted-in project scan emits counts first."""
    request_id: str | None = None
    try:
        frame = _loads_strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _encode_frame(_error_envelope(None, "invalid_request"))

    if not isinstance(frame, dict):
        return _encode_frame(_error_envelope(None, "invalid_request"))

    raw_id = frame.get("id")
    if isinstance(raw_id, str) and _ID_PATTERN.fullmatch(raw_id):
        request_id = raw_id
    else:
        return _encode_frame(_error_envelope(None, "invalid_request_id"))

    streaming = frame.get("inventory_progress") is True
    expected = _ENVELOPE_KEYS | {"inventory_progress"} if streaming else _ENVELOPE_KEYS
    if set(frame) != expected:
        return _encode_frame(_error_envelope(request_id, "invalid_request"))

    kind = frame.get("kind")
    project_path = frame.get("project")
    payload = frame.get("request")
    if not isinstance(kind, str) or kind not in ("studio", "outline"):
        return _encode_frame(_error_envelope(request_id, "invalid_dispatch_kind"))
    if not isinstance(project_path, str) or not project_path.startswith("/"):
        return _encode_frame(_error_envelope(request_id, "wrong_project"))
    if not isinstance(payload, dict):
        return _encode_frame(_error_envelope(request_id, "invalid_request"))

    progress = None
    if streaming:
        action = payload.get("action")
        if kind != "studio" or emit is None or not isinstance(action, str) or action not in _INVENTORY_ACTIONS:
            return _encode_frame(_error_envelope(request_id, "invalid_request"))

        def report(visited: int, files: int) -> None:
            event = {"visited": visited, "files": files}
            emit(_encode_frame({"id": request_id, "ok": True, "inventory": event}))

        progress = report

    if kind == "studio":
        try:
            result, reply_limit = dispatch(kind, project_path, payload, owner, inventory_progress=progress)
            encoded = _encode_frame({"id": request_id, "ok": True, "result": result})
            if len(encoded) > reply_limit:
                raise ValueError("reply_too_large")
            return encoded
        except (
            ValueError,
            OSError,
            KeyError,
            TypeError,
            IndexError,
            OverflowError,
            RecursionError,
            sqlite3.Error,
        ) as error:
            refusal = refusal_body(error)
            return _encode_frame(
                _error_envelope(request_id, refusal["error"], detail=refusal.get("detail"))
            )

    # kind == "outline"
    desktop = _desktop_module()
    request_error_cls = desktop.RequestError
    try:
        result, reply_limit = dispatch(kind, project_path, payload, owner)
        encoded = _encode_frame({"id": request_id, "ok": True, "result": result})
        if len(encoded) > reply_limit:
            return _encode_frame(_error_envelope(request_id, "reply_too_large"))
        return encoded
    except (ProjectError, OutlineError) as error:
        return _encode_frame(_error_envelope(request_id, str(error.code)))
    except request_error_cls as error:
        return _encode_frame(_error_envelope(request_id, str(error)))
    except ValueError as error:
        desc = str(error)
        code = desc if re.fullmatch(r"[a-z][a-z_0-9]{1,64}", desc) else "invalid_request"
        return _encode_frame(_error_envelope(request_id, code))
    except RecursionError:
        return _encode_frame(_error_envelope(request_id, "invalid_request"))
    except OSError as error:
        return _encode_frame(_error_envelope(request_id, system_code(error)))


def _isolate_protocol_stdout() -> Any:
    """Duplicate fd 1 for exclusive protocol writes and redirect fd 1 to /dev/null."""
    protocol_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)
    return os.fdopen(protocol_fd, "wb", buffering=0)


class _WorkerShutdown(BaseException):
    """Internal signal used to unwind blocking stdin reads cleanly on SIGTERM."""


def main(argv: list[str] | None = None) -> int:
    offline()
    os.umask(0o077)
    args = sys.argv if argv is None else argv
    protocol_out = _isolate_protocol_stdout()

    def _handle_term(_signum: int, _frame: Any) -> None:
        raise _WorkerShutdown()

    signal.signal(signal.SIGTERM, _handle_term)

    try:
        with open(os.devnull, "w", encoding="utf-8") as null_stdout, protocol_out:
            sys.stdout = null_stdout
            if len(args) != 2:
                protocol_out.write(_encode_frame(_error_envelope(None, "invalid_arguments")))
                return 1
            owner = Path(args[1])
            try:
                _validate_owner(owner)
            except ValueError:
                protocol_out.write(_encode_frame(_error_envelope(None, "unsafe_owner")))
                return 1
            # Preload outline responder once so every request stays warm in-process.
            _desktop_module()

            stdin = sys.stdin.buffer
            while True:
                raw = stdin.readline(_LINE_BYTES_MAX + 1)
                if not raw:
                    return 0
                if len(raw) > _LINE_BYTES_MAX:
                    protocol_out.write(_encode_frame(_error_envelope(None, "request_too_large")))
                    return 1
                reply = handle_line(raw, owner, emit=protocol_out.write)
                protocol_out.write(reply)
    except (_WorkerShutdown, BrokenPipeError):
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
