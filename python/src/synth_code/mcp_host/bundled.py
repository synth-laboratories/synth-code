"""MCP servers that ship inside this package.

A bundled server needs no registration, only the workspace enablement and trust every server
needs. It is the only kind that is told who is asking: `caller_meta` puts the workspace and run
Core named into the request's `_meta`, apart from the arguments a model wrote. A third-party
server never receives either.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Final

from ..edition import Feature, feature_available
from ..limits import LIMITS
from ..memory_paths import HOME_ENV
from .refusal import Code, McpRefusal, Stage
from .registry import Home, OpenFiles, ServerDef, Workspace

__all__ = ("CALLER_META", "INDEX", "NOTEBOOK", "caller_meta", "definition", "for_caller", "is_bundled", "notebook_state")

NOTEBOOK: Final = "synth-notebook"
INDEX: Final = "synth-index"
CALLER_META: Final = "ai.usesynth/caller"

_PACKAGE_ROOT: Final = Path(__file__).resolve().parents[2]
# `-I` ignores PYTHONPATH, so the server is told where this host's own package is. A source
# checkout and an installed release then both start the server they belong to.
_START: Final = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from synth_code.notebook_run_server import main; main(sys.argv[1:])"
)
_START_INDEX: Final = (
    "import sys; sys.path[:0] = sys.argv[1:3]; "
    "from synth_code_plugins.synth_index.agent_server import main; main()"
)


def is_bundled(server_id: str, *, available: Callable[[Feature], bool] = feature_available) -> bool:
    # A build without the Index feature has no such server, and says so as for any unknown one.
    return server_id == NOTEBOOK or (server_id == INDEX and available(Feature.INDEX))


def _plugin_root() -> Path:
    """The directory that holds the pack. This host also runs where no pack is installed."""
    try:
        spec = find_spec("synth_code_plugins.synth_index")
    except ModuleNotFoundError:
        spec = None
    if spec is None or spec.origin is None:
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"the {INDEX!r} pack is not installed in this build")
    return Path(spec.origin).resolve().parents[2]


def notebook_state(home: Home) -> Path:
    """Where Connect leaves one small file per connected run, and the server looks for it."""
    return home.state / "notebook"


def definition(home: Home, server_id: str) -> ServerDef:
    if not is_bundled(server_id):
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"no server {server_id!r} ships with Synth Code")
    if server_id == INDEX:
        # No sandbox: the sandbox denies the network and the owner's sign-in, and this server is
        # our own code that needs both. The model reaches only its schema-checked arguments.
        argv = (sys.executable, "-I", "-c", _START_INDEX, str(_PACKAGE_ROOT), str(_plugin_root()))
        return ServerDef(
            id=server_id, transport="stdio", catalog=server_id, argv=argv, auth="none", bundled=True, sandbox=False,
            call_timeout_seconds=LIMITS.mcp_index_call_timeout_seconds,
        )
    argv = (sys.executable, "-I", "-c", _START, str(_PACKAGE_ROOT), "--state", str(notebook_state(home)))
    # A person may keep Synth Code's state, and with it the research record, in another place.
    return ServerDef(
        id=server_id, transport="stdio", catalog=server_id, argv=argv, env_map=(HOME_ENV,), auth="none", bundled=True
    )


def for_caller(home: Home, server: ServerDef, workspace: Workspace) -> ServerDef:
    """SERVER as it is started to answer this run: the notebook server gets this run's own store.

    Actor: the notebook server. Operation: record a call and keep a proposal. Resource: the owner's
    notebook store. Authority: the owner connected this notebook to this run, which Core names.
    """
    if not server.bundled or server.id != NOTEBOOK or workspace.directory is None or workspace.run is None:
        return server
    from ..notebook_connection import ConnectionRefused, RunIdentity
    from ..notebook_run_locator import RUN_FILES, find

    try:
        located = find(notebook_state(home), RunIdentity(os.path.realpath(workspace.directory), workspace.run))
    except (ConnectionRefused, OSError, ValueError):
        return server  # It changes nothing, and answers this call with the reason itself.
    return replace(server, files=OpenFiles(Path(os.path.realpath(located.owner)), RUN_FILES))


def caller_meta(server: ServerDef, workspace: Workspace) -> dict[str, Any] | None:
    """The request `_meta` for one call: the caller for a bundled server, nothing for any other."""
    if not server.bundled:
        return None
    if workspace.directory is None or workspace.run is None:
        raise McpRefusal(
            Code.CALLER_UNNAMED, Stage.GRANT, f"{server.id!r} answers a named run, and this request names none"
        )
    return {CALLER_META: {"workspace": os.path.realpath(workspace.directory), "run": workspace.run}}
