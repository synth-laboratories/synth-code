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

from ..edition import ACCOUNT_ENVIRONMENT, Feature, feature_available
from ..limits import LIMITS
from ..memory_paths import HOME_ENV
from .refusal import Code, McpRefusal, Stage
from .registry import CatalogEntry, Home, OpenFiles, ServerDef, Workspace, check_auth_binding, curated, valid_server_url

__all__ = (
    "BUNDLED_CATALOG_IDS", "CALLER_META", "CONFINES_LEAN", "HILLCLIMB", "INDEX", "MAY_CHANGE", "NOTEBOOK", "NOTEBOOK_STATE", "PARADIGM", "PAYER_META",
    "SYNTH_CHQ", "SYNTH_CLOUD", "SYNTH_DOCS",
    "admit_notebook_read", "bundled_catalog_definition", "bundled_catalog_entries", "caller_meta", "check_index_arguments", "definition",
    "for_caller", "index_state", "is_bundled", "is_bundled_catalog", "notebook_state", "shipped",
)

NOTEBOOK: Final = "synth-notebook"
INDEX: Final = "synth-index"
SYNTH_CLOUD: Final = "synth-cloud"
SYNTH_CHQ: Final = "synth-chq"
SYNTH_DOCS: Final = "synth-docs"
PARADIGM: Final = "paradigm"
HILLCLIMB: Final = "hillclimb"
BUNDLED_CATALOG_IDS: Final[tuple[str, ...]] = (
    SYNTH_CLOUD,
    SYNTH_CHQ,
    SYNTH_DOCS,
    PARADIGM,
    HILLCLIMB,
)
NOTEBOOK_STATE: Final = "state/notebook"  # in the MCP home
CALLER_META: Final = "ai.usesynth/caller"
# Tools of the notebook server that start Lean in a sandbox of its own.
CONFINES_LEAN: Final = frozenset({"notebook_lean_try", "notebook_lean_close"})

PAYER_META: Final = "ai.usesynth/payer"

# What each server really changes. The Index server has no sandbox, but it is this package's own code: the only file of
# its own is the list of sources it last gave, and only a paid call or a cancel changes anything at Synth.
MAY_CHANGE: Final = {
    NOTEBOOK: ("its own temporary folder", "the proposals and the record of calls of a notebook connected to the run"),
    INDEX: ("your Synth sign-in, when it is renewed", "the saved list of the Index sources you can choose", "the balance of the organization that pays, by paid searches and reads"),
}

_PACKAGE_ROOT: Final = Path(__file__).resolve().parents[2]
# `-I` ignores PYTHONPATH, so the server is told where this host's own package is. A source
# checkout and an installed release then both start the server they belong to.
_START: Final = (
    "import sys; sys.path.insert(0, sys.argv.pop(1)); "
    "from synth_code.notebook_run_server import main; main(sys.argv[1:])"
)
_START_INDEX: Final = (
    "import sys; sys.path[:0] = sys.argv[1:3]; "
    "from synth_code_plugins.synth_index.agent_server import main; main(sys.argv[3])"
)


def is_bundled(server_id: str, *, available: Callable[[Feature], bool] = feature_available) -> bool:
    # A build without the Index feature has no such server, and says so as for any unknown one.
    return server_id == NOTEBOOK or (server_id == INDEX and available(Feature.INDEX_TOOLS))


def is_bundled_catalog(server_id: str) -> bool:
    """Whether `server_id` is one of the v0.0.9 first-party curated MCP catalog entries."""
    return server_id in BUNDLED_CATALOG_IDS


def bundled_catalog_entries() -> tuple[CatalogEntry, ...]:
    """Return every v0.0.9 bundled catalog entry (`synth-cloud`, `synth-chq`, `synth-docs`, `paradigm`, `hillclimb`)."""
    return tuple(curated(catalog_id) for catalog_id in BUNDLED_CATALOG_IDS)


def bundled_catalog_definition(
    catalog_id: str,
    *,
    server_id: str | None = None,
    url: str | None = None,
    account: str | None = None,
    client_id: str | None = None,
    callback_port: int | None = None,
) -> ServerDef:
    """Build a fail-closed `ServerDef` for a bundled v0.0.9 catalog server with optional multi-account binding."""
    from .auth import validate_account_label

    if not is_bundled_catalog(catalog_id):
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"unknown bundled catalog server {catalog_id!r}")
    entry = curated(catalog_id)
    target_url = entry.url if url is None else url
    if not valid_server_url(target_url):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REGISTRY, f"invalid URL for bundled catalog {catalog_id!r}")
    validated_account = None if account is None else validate_account_label(account)
    if validated_account is not None and entry.auth != "oauth":
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.REGISTRY,
            f"bundled catalog {catalog_id!r} uses auth={entry.auth!r} and does not accept an OAuth account label",
        )
    server = ServerDef(
        id=server_id or entry.id,
        url=target_url,
        transport=entry.transport,
        catalog=entry.id,
        scopes=entry.scopes or None,
        client_id=client_id,
        callback_port=callback_port,
        account=validated_account,
        auth=entry.auth,
        auth_token_env=entry.auth_token_env,
        bundled=False,
    )
    check_auth_binding(server)
    return server


def shipped(home: Home) -> list[ServerDef]:
    """The servers that this build can start. A build without a pack does not list that pack's server."""
    return [definition(home, name) for name in (NOTEBOOK, INDEX) if is_bundled(name) and (name != INDEX or _installed())]


def _installed() -> bool:
    try:
        return bool(_plugin_root())
    except McpRefusal:
        return False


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
    return home.root / NOTEBOOK_STATE


def index_state(home: Home) -> Path:
    """Where the Index server saves the list of sources it gave, and the terminal what a person chose from it."""
    return home.state / "index-sources"


def definition(home: Home, server_id: str) -> ServerDef:
    if not is_bundled(server_id):
        raise McpRefusal(Code.SERVER_UNKNOWN, Stage.REGISTRY, f"no server {server_id!r} ships with Synth Code")
    if server_id == INDEX:
        # No sandbox: the sandbox denies the network and the owner's sign-in, and this server is
        # our own code that needs both. The model reaches only its schema-checked arguments.
        argv = (sys.executable, "-I", "-c", _START_INDEX, str(_PACKAGE_ROOT), str(_plugin_root()), str(index_state(home)))
        # It reads the sign-in that the terminal reads: otherwise a client that is set to another
        # origin or bound to one organization would ask, and charge, a different account here.
        return ServerDef(
            id=server_id, transport="stdio", catalog=server_id, argv=argv, env_map=ACCOUNT_ENVIRONMENT, auth="none",
            bundled=True, sandbox=False, call_timeout_seconds=LIMITS.mcp_index_call_timeout_seconds,
        )
    argv = (sys.executable, "-I", "-c", _START, str(_PACKAGE_ROOT), "--state", str(notebook_state(home)))
    # A person may keep Synth Code's state, and with it the research record, in another place.
    return ServerDef(
        id=server_id, transport="stdio", catalog=server_id, argv=argv, env_map=(HOME_ENV,), auth="none", bundled=True
    )


def for_caller(home: Home, server: ServerDef, workspace: Workspace, tool: str | None = None) -> ServerDef:
    """SERVER as it is started to answer this run: the notebook server gets this run's own store.

    Actor: the notebook server. Operation: record a call and keep a proposal. Resource: the owner's
    notebook store. Authority: the owner connected this notebook to this run, which Core names.

    For the one call of a tool in ``CONFINES_LEAN``, which a person approved on a card, the server starts
    without the sandbox around it: macOS refuses a sandbox inside another, and Lean needs its own, which
    is closer (no network, no read of the project or the home folder). The server is our own code, and
    the model reaches only its schema-checked arguments.
    """
    if not server.bundled or server.id != NOTEBOOK or workspace.directory is None or workspace.run is None:
        return server
    from ..notebook_connection import ConnectionRefused, RunIdentity
    from ..notebook_run_locator import RUN_FILES, find

    try:
        located = find(notebook_state(home), RunIdentity(os.path.realpath(workspace.directory), workspace.run))
    except (ConnectionRefused, OSError, ValueError):
        return server  # It changes nothing, and answers this call with the reason itself.
    if tool in CONFINES_LEAN:
        return replace(server, sandbox=False)
    return replace(server, files=OpenFiles(Path(os.path.realpath(located.owner)), RUN_FILES))


def admit_notebook_read(home: Home, server: ServerDef, workspace: Workspace) -> None:
    """Refuse a call to the notebook server when the asking agent's model may not get that notebook's text."""
    if server.id != NOTEBOOK or not server.bundled or workspace.directory is None or workspace.run is None:
        return
    from ..model_request import RequestRefused
    from ..run_reach import admit_read

    try:
        admit_read(notebook_state(home), workspace.directory, workspace.run, workspace.role)
    except RequestRefused as refused:
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, refused.detail) from refused


def check_index_arguments(home: Home, workspace: Workspace, server: ServerDef, tool: str, arguments: dict[str, Any]) -> bool:
    """Whether the call may charge the owner. Refuses arguments that the Index server would not take.

    Nothing is started or sent. A source must be on the list that this workspace was last given.
    """
    if server.id != INDEX:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"only {INDEX!r} answers this, not {server.id!r}")
    _plugin_root()
    from synth_code_plugins.synth_index.agent_tools import (  # The pack may be absent.
        IndexRefused,
        check_arguments,
    )
    from synth_code_plugins.synth_index.source_choice import SourceChoices

    choices = None if workspace.directory is None else SourceChoices.of(index_state(home), workspace.directory)
    try:
        return check_arguments(tool, arguments, choices).charges
    except IndexRefused as refused:
        cause = f"{refused.payload['cause']}. {refused.payload['next']}"
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, cause) from None


def caller_meta(server: ServerDef, workspace: Workspace, payer: object = None) -> dict[str, Any] | None:
    """The request `_meta` for one call: the caller for a bundled server, nothing for any other.

    Index receives the turn and, for paid calls, the payer named on its approval card.
    """
    if not server.bundled:
        return None
    if workspace.directory is None or workspace.run is None:
        raise McpRefusal(
            Code.CALLER_UNNAMED, Stage.GRANT, f"{server.id!r} answers a named run, and this request names none"
        )
    caller = {"workspace": os.path.realpath(workspace.directory), "run": workspace.run}
    if server.id == INDEX and workspace.turn is not None:
        caller["turn"] = workspace.turn
    if server.id == INDEX and payer is not None:
        return {CALLER_META: caller, PAYER_META: payer}
    return {CALLER_META: caller}
