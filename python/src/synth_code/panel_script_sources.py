"""Which panel scripts a session runs: the person's own, those of enabled plugins, and one the project offers.

A project's script is somebody else's text. It runs only after the person allowed exactly those bytes for that
folder, and a change makes it wait again. The answer is kept in the person's own folder, where a project cannot
write it. A plugin's script is part of the package bytes the person approved when they installed the plugin.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final, TypeAlias

from .block_lua_api import ScriptCode
from .panel_script_types import SCRIPT, Choice, ProjectScript, RefusedScript, ScriptOrigin, ScriptSources
from .preference_files import exclusive_writer, read_json_object, write_json_object
from .project_file import open_folder
from .surface_lua import LuaScriptSource, SurfaceLuaError, load_orchestration_sources

if TYPE_CHECKING:
    from .plugin_runtime.active_packages import Activation

__all__ = (
    "PROJECT_SCRIPT", "ScriptStamp", "decide", "gather", "home", "project_script", "script_stamp", "user_script",
)

_PROJECT_FOLDER: Final = ".synth-code"
PROJECT_SCRIPT: Final = f"{_PROJECT_FOLDER}/{SCRIPT}"
_CHOICES: Final = "panel-scripts.json"
ScriptStamp: TypeAlias = tuple["tuple[int, int] | Activation | str | None", ...]


def home() -> Path:
    explicit = os.environ.get("SYNTH_CODE_HOME")
    return Path(explicit).expanduser() if explicit and explicit.strip() else Path.home() / ".synth-code"


def user_script() -> Path:
    return home() / SCRIPT


def _source(raw: bytes, name: str, origin: ScriptOrigin) -> LuaScriptSource:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise SurfaceLuaError("The script is not UTF-8 text", code=ScriptCode.SYNTAX.value) from error
    return LuaScriptSource(name=name, source=text, origin=origin.value)


def _choices() -> dict[str, dict[str, str]]:
    data = read_json_object(home() / _CHOICES)
    if data is None:
        return {}
    if data.get("schema") != 1 or not isinstance(data.get("projects"), dict):
        raise ValueError("incompatible_panel_script_choices")
    return data["projects"]


def _choice(workspace: Path, sha256: str) -> Choice:
    match _choices().get(str(workspace)):
        case {"sha256": known, "choice": Choice.ALLOWED.value} if known == sha256:
            return Choice.ALLOWED
        case {"sha256": known, "choice": Choice.OFF.value} if known == sha256:
            return Choice.OFF
        case _:
            return Choice.WAITING


def project_script(workspace: Path) -> ProjectScript | None:
    """The script this folder offers, and what the person said about these bytes."""
    workspace = workspace.resolve()
    if workspace / PROJECT_SCRIPT == user_script().resolve():
        return None
    try:
        # An empty workspace needs no package runtime. Only capture_at can supply script bytes.
        with open_folder(workspace, (_PROJECT_FOLDER,)) as folder:
            os.stat(SCRIPT, dir_fd=folder, follow_symlinks=False)
            from .plugin_runtime.package_files import capture_at

            raw, _ = capture_at(folder, SCRIPT)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise SurfaceLuaError("The project's script is not a plain file in its folder",
                              code=ScriptCode.UNSAFE_PATH.value) from error
    source = _source(raw, PROJECT_SCRIPT, ScriptOrigin.PROJECT)
    try:
        return ProjectScript(workspace, source, _choice(workspace, source.sha256))
    except (OSError, ValueError) as error:
        raise SurfaceLuaError("The saved answers for project scripts cannot be read",
                              code=ScriptCode.UNREADABLE.value) from error


def decide(shown: ProjectScript, choice: Choice) -> ProjectScript:
    """Keep the person's answer for the bytes they were shown. Other bytes in the file are not answered."""
    path = home() / _CHOICES
    with exclusive_writer(path):
        kept = _choices() | {str(shown.workspace): {"sha256": shown.source.sha256, "choice": choice.value}}
        write_json_object(path, {"schema": 1, "projects": kept})
    return ProjectScript(shown.workspace, shown.source, choice)


def _plugins(workspace: Path) -> Iterator[LuaScriptSource | RefusedScript]:
    """The scripts of the plugins that are on, from bytes that still have the approved digest."""
    from .plugin_runtime.active_packages import ActivePackages, read_activation, stage_package, store_folder
    from .plugin_runtime.package_files import capture_file

    try:
        activation = read_activation(workspace)
        if activation is None:
            return
        packages = ActivePackages.decode(workspace, activation)
    except (OSError, ValueError) as error:
        yield _refused("plugins", error)
        return
    for plugin in sorted(packages.versions):
        name, record = f"{plugin}/{SCRIPT}", packages.records[plugin]
        try:
            capture_file(workspace, f"{store_folder(record)}/{SCRIPT}")
            with TemporaryDirectory(prefix="synth-panel-script-") as scratch:
                package = Path(scratch).resolve() / "package"
                stage_package(workspace, record, package, packages.versions)
                yield _source((package / SCRIPT).read_bytes(), name, ScriptOrigin.PACK)
        except FileNotFoundError:
            continue
        except SurfaceLuaError as error:
            yield RefusedScript(name, ScriptOrigin.PACK, error)
        except (OSError, ValueError) as error:
            yield _refused(name, error)


def _saved_at(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None  # The next load says why it cannot be read.
    return info.st_mtime_ns, info.st_size


def script_stamp(workspace: Path) -> ScriptStamp:
    """Changes when a script of the session, an answer about one, or the set of enabled plugins is saved again."""
    from .plugin_runtime.active_packages import read_activation

    plugins: Activation | str | None
    try:
        plugins = read_activation(workspace)
    except (OSError, ValueError) as error:
        plugins = str(error)  # `gather` reports it as a refused source.
    return (*map(_saved_at, (user_script(), home() / _CHOICES, workspace / PROJECT_SCRIPT)), plugins)


def _refused(name: str, cause: Exception) -> RefusedScript:
    error = SurfaceLuaError("The plugin's files are not the approved ones", code=ScriptCode.UNREADABLE.value)
    error.__cause__ = cause
    return RefusedScript(name, ScriptOrigin.PACK, error)


def gather(workspace: Path) -> ScriptSources:
    """The person's script first: when two scripts bind one key, the first one has it."""
    refused: list[RefusedScript] = []
    own: tuple[LuaScriptSource, ...] = ()
    try:
        own = load_orchestration_sources(user_script=user_script()).scripts
    except SurfaceLuaError as error:
        refused.append(RefusedScript(SCRIPT, ScriptOrigin.USER, error))
    plugins: list[LuaScriptSource] = []
    for item in _plugins(workspace):
        (plugins if isinstance(item, LuaScriptSource) else refused).append(item)
    project = None
    try:
        project = project_script(workspace)
    except SurfaceLuaError as error:
        refused.append(RefusedScript(PROJECT_SCRIPT, ScriptOrigin.PROJECT, error))
    offered = load_orchestration_sources(
        project_script=None if project is None else project.source,
        approved_project_sha256=project.source.sha256 if project and project.choice is Choice.ALLOWED else None,
    ).scripts
    return ScriptSources((*own, *plugins, *offered), tuple(refused), project)
