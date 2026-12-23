"""Toolchain settings: status, version checks and the owner's selections."""

from __future__ import annotations

import contextlib
import os
import platform
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from . import notebook_lean_setting as lean_setting
from . import notebook_lean_worker as lean_worker
from . import notebook_local_runtime as local_runtime
from . import notebook_paper_build as tex
from . import notebook_python_env as python_env
from . import notebook_python_prepare as python_prepare
from . import notebook_runtime as runtime
from .limits import LIMITS
from .notebook_policy import TIMEOUT_SECONDS_MAX
from .notebook_studio_error import StudioError

__all__ = ("configure", "prepare", "scoped_tool_env", "status")


@contextlib.contextmanager
def scoped_tool_env(
    resolved: runtime.ResolvedToolchains,
    local_rt: local_runtime.LocalRuntimeConfig | None = None,
):
    injected: dict[str, str] = {}
    if "SYNTH_NOTEBOOK_LEAN" not in os.environ and resolved.lean.executable is not None:
        injected["SYNTH_NOTEBOOK_LEAN"] = str(resolved.lean.executable)
    if (
        "SYNTH_NOTEBOOK_TEX_ROOT" not in os.environ
        and "SYNTH_NOTEBOOK_TEX_BIN" not in os.environ
        and resolved.tex.tex_root is not None
        and resolved.tex.tex_bin is not None
    ):
        injected["SYNTH_NOTEBOOK_TEX_ROOT"] = str(resolved.tex.tex_root)
        injected["SYNTH_NOTEBOOK_TEX_BIN"] = str(resolved.tex.tex_bin)
    if (
        "SYNTH_NOTEBOOK_MODEL" not in os.environ
        and resolved.model.available
        and resolved.model.path is not None
    ):
        injected["SYNTH_NOTEBOOK_MODEL"] = str(resolved.model.path)
    if (
        local_rt is not None
        and local_rt.kind != local_runtime.LocalRuntimeKind.BUNDLED
        and "SYNTH_NOTEBOOK_MODEL_RUNTIME" not in os.environ
        and "SYNTH_NOTEBOOK_MODEL_URL" not in os.environ
    ):
        injected["SYNTH_NOTEBOOK_MODEL_RUNTIME"] = local_rt.kind.value
        if local_rt.base_url is not None:
            injected["SYNTH_NOTEBOOK_MODEL_URL"] = local_rt.base_url
        if local_rt.model_name is not None and "SYNTH_NOTEBOOK_MODEL_NAME" not in os.environ:
            injected["SYNTH_NOTEBOOK_MODEL_NAME"] = local_rt.model_name
    for key, value in injected.items():
        os.environ[key] = value
    try:
        yield
    finally:
        for key in injected:
            os.environ.pop(key, None)


def _toolchains_payload(
    resolved: runtime.ResolvedToolchains,
    local_rt: local_runtime.LocalRuntimeConfig | None = None,
) -> dict:
    rt = local_rt if local_rt is not None else local_runtime.LocalRuntimeConfig()
    return {
        "lean": {
            "status": resolved.lean.status,
            "source": str(resolved.lean.source),
            "path": resolved.lean.display_path,
            "configured_path": resolved.lean.configured_path,
            "pinned_by_env": resolved.lean.pinned_by_env,
            "error": str(resolved.lean.error) if resolved.lean.error else None,
        },
        "tex": {
            "status": resolved.tex.status,
            "source": str(resolved.tex.source),
            "path": resolved.tex.display_path,
            "tex_root": str(resolved.tex.tex_root) if resolved.tex.tex_root else None,
            "tex_bin": str(resolved.tex.tex_bin) if resolved.tex.tex_bin else None,
            "configured_root": resolved.tex.configured_root,
            "configured_bin": resolved.tex.configured_bin,
            "pinned_by_env": resolved.tex.pinned_by_env,
            "error": str(resolved.tex.error) if resolved.tex.error else None,
        },
        "model": {
            "status": resolved.model.status,
            "source": str(resolved.model.source),
            "path": resolved.model.display_path,
            "name": resolved.model.name,
            "configured_path": resolved.model.configured_path,
            "pinned_by_env": resolved.model.pinned_by_env,
            "error": str(resolved.model.error) if resolved.model.error else None,
        },
        "local_runtime": {
            **rt.to_dict(),
            "presets": dict(local_runtime.RUNTIME_PRESETS),
            "pinned_by_env": (
                "SYNTH_NOTEBOOK_MODEL_RUNTIME" in os.environ
                or "SYNTH_NOTEBOOK_MODEL_URL" in os.environ
            ),
        },
    }


def _cell_python_item(
    entry: python_env.PythonEnvStatus, found: python_env.PythonEnvironment | None, error: str | None
) -> dict[str, str | None]:
    item: dict[str, str | None] = {
        "tool": "Cell Python",
        "path": str(entry.path),
        "version": entry.version,
        "state": "unverified" if entry.error is None else "invalid",
        "source": str(entry.source),
    }
    if entry.error is not None:
        return {**item, "error": str(entry.error)}
    if error is not None:
        return {**item, "state": "incompatible", "error": error}
    if found is None:
        return item
    return {**item, "state": "available", "version": found.version.partition(" ")[0]}


def _cell_python(
    owner: Path, *, probe: bool, forbidden_roots: tuple[Path, ...]
) -> tuple[dict[str, str | None] | None, dict[str, object]]:
    """The selected environment's runtime entry, when there is one, and its settings row."""
    entry = python_env.describe_python_env(owner, forbidden_roots=forbidden_roots)
    settings: dict[str, object] = {**entry.to_json_dict(), "preparation": None}
    if entry.configured_path is None:
        return None, settings
    if entry.error is not None:
        return _cell_python_item(entry, None, None), settings
    found = error = None
    if probe:
        try:
            found = python_env.selected_python_env(owner, forbidden_roots=forbidden_roots)
        except runtime.RuntimeConfigError as exc:
            error = str(exc.code)
        else:
            if found is None:
                raise StudioError(str(runtime.RuntimeRefusal.PYTHON_ENV_CHANGED))
    settings["preparation"] = _preparation(owner, entry.path, found)
    return _cell_python_item(entry, found, error), settings


def _preparation(
    owner: Path, root: Path, found: python_env.PythonEnvironment | None
) -> dict[str, str | None]:
    """The last preparation of this folder. Only a probed environment can say it still applies."""
    try:
        last = python_prepare.last_preparation(owner, root)
        if found is not None:
            state = python_prepare.preparation_state(owner, found)
        elif last is None:
            state = python_prepare.PreparationState.NOT_PREPARED
        else:
            state = python_prepare.PreparationState.PREPARED
    except runtime.RuntimeConfigError as exc:
        return {"state": "invalid", "prepared_at": None, "error": str(exc.code)}
    return {"state": str(state), "prepared_at": None if last is None else last.prepared_at, "error": None}


def status(owner, *, probe, forbidden_roots=()):
    resolved = runtime.resolve_toolchains(owner, forbidden_roots=forbidden_roots)
    items = [
        {
            "tool": "Python",
            "state": "available" if sys.version_info >= (3, 11) else "incompatible",
            "path": str(Path(sys.executable).resolve()),
            "version": platform.python_version(),
            "source": "env" if "SYNTH_NOTEBOOK_PYTHON" in os.environ else "detected",
        }
    ]
    cell_python, cell_python_settings = _cell_python(owner, probe=probe, forbidden_roots=forbidden_roots)
    if cell_python is not None:
        items.append(cell_python)
    lean = resolved.lean
    lean_item: dict[str, object] = {
        "tool": "Lean",
        "path": lean.display_path,
        "state": lean.state,
        "source": str(lean.source),
    }
    if lean.error is not None:
        lean_item["error"] = str(lean.error)
    if probe and lean.executable is not None:
        with tempfile.TemporaryDirectory(dir=owner, prefix="probe-") as scratch:
            probed = lean_worker.run_lean(lean.executable, Path(scratch), ("--version",), 10)
        if isinstance(probed, lean_worker.LeanStopped):
            lean_item.update(version=None, state="unverified", error=str(probed.reason))
        else:
            supported = probed.code == 0 and "version 4." in probed.output
            lean_item.update(
                version=probed.output.strip()[:LIMITS.notebook_tool_version_chars],
                state="available" if supported else "incompatible",
            )
    items.append(lean_item)

    tex_info = resolved.tex
    if tex_info.tex_root is not None and tex_info.tools:
        for name, executable in tex_info.tools.items():
            item: dict[str, object] = {
                "tool": name,
                "path": str(executable),
                "state": "unverified",
                "source": str(tex_info.source),
            }
            if probe:
                with tempfile.TemporaryDirectory(dir=owner, prefix="probe-") as scratch:
                    code, version = tex.tool_version(
                        executable, tex_info.tex_root, Path(scratch), deadline=time.monotonic() + 10,
                    )
                item.update(
                    version=next(
                        (
                            line
                            for line in version.splitlines()
                            if name in {"latexmk", "synctex"} and "version" in line.lower()
                        ),
                        version.strip().split("\n")[0],
                    )[:LIMITS.notebook_tool_version_chars],
                    state="available"
                    if code == 0
                    else "unverified"
                    if name == "synctex"
                    else "incompatible",
                )
            items.append(item)
    else:
        tex_item: dict[str, object] = {
            "tool": "TeX",
            "path": tex_info.display_path,
            "state": tex_info.state,
            "source": str(tex_info.source),
        }
        if tex_info.error is not None:
            tex_item["error"] = str(tex_info.error)
        items.append(tex_item)

    try:
        local_rt = runtime.resolve_local_runtime(owner)
        model_payload = local_runtime.resolve_active_runtime(
            local_rt,
            bundled_describe=resolved.model.to_model_dict,
            probe=probe,
        )
    except (runtime.RuntimeConfigError, local_runtime.LocalRuntimeError) as exc:
        raise StudioError(str(exc.code)) from exc
    return {
        "runtimes": items,
        "model": model_payload,
        "toolchains": {
            **_toolchains_payload(resolved, local_rt),
            "python_env": cell_python_settings,
            "lean_project": lean_setting.describe_lean_project(owner, forbidden_roots=forbidden_roots).to_json_dict(),
        },
        "network": False,
        "profile": str(owner),
    }


def configure(owner, forbidden_roots, params):
    if set(params) - {"tool", "mode", "path", "tex_root", "runtime", "url", "model_name"}:
        raise StudioError("invalid_request")
    tool = params.get("tool")
    mode = params.get("mode")
    path = params.get("path")
    tex_root = params.get("tex_root")
    runtime_kind = params.get("runtime")
    url = params.get("url")
    model_name = params.get("model_name")
    if (
        not isinstance(tool, str)
        or not isinstance(mode, str)
        or (path is not None and not isinstance(path, str))
        or (tex_root is not None and not isinstance(tex_root, str))
        or (runtime_kind is not None and not isinstance(runtime_kind, str))
        or (url is not None and not isinstance(url, str))
        or (model_name is not None and not isinstance(model_name, str))
    ):
        raise StudioError("invalid_request")
    try:
        _, detected = runtime.configure_toolchain(
            owner,
            tool=tool,
            mode=mode,
            path=path,
            tex_root=tex_root,
            runtime_kind=runtime_kind,
            url=url,
            model_name=model_name,
            forbidden_roots=forbidden_roots,
        )
    except runtime.RuntimeConfigError as exc:
        raise StudioError(str(exc.code)) from exc
    result = status(owner, probe=False, forbidden_roots=forbidden_roots)
    result["configured"] = {"tool": tool, "mode": mode, "detected": detected}
    return result


def prepare(owner: Path, forbidden_roots: tuple[Path, ...], params: dict) -> dict:
    """Prepare the selected cell environment within the limit the owner's request names."""
    seconds = params.get("timeout_seconds")
    if (
        set(params) != {"tool", "timeout_seconds"}
        or params["tool"] != "python_env"
        or type(seconds) is not int
        or not 1 <= seconds <= TIMEOUT_SECONDS_MAX
    ):
        raise StudioError("invalid_request")
    try:
        receipt = python_prepare.prepare_selected_env(owner, seconds=seconds, forbidden_roots=forbidden_roots)
    except runtime.RuntimeConfigError as exc:
        raise StudioError(str(exc.code)) from exc
    result = status(owner, probe=False, forbidden_roots=forbidden_roots)
    result["prepared"] = asdict(receipt)
    return result
