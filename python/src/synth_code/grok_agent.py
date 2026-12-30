"""Grok Build as an outside agent (SUB-1537): single-shot `grok ... -p` inside the pinned box image.

Grok Build (`grok` 1.0.116) is preinstalled in the pinned Docker proof sandbox image at `/usr/local/bin/grok` rather
than unpacked from a separate archive. The box is the only limit (`--always-approve`, `--permission-mode
bypassPermissions`, `--sandbox off`, `--no-auto-update`, `--disable-web-search`, `--no-memory`, `--no-subagents`,
`--no-plan`), and the key broker allows only `POST /v1/responses` and `POST /v1/chat/completions` to `api.x.ai` for
the single named model with a per-run stand-in `XAI_API_KEY` and `store: false`.

`$GROK_HOME/config.toml` pins the single model to the broker's `{origin}/xai/v1` base URL with `api_backend =
"responses"` (which sends `store: false` natively and does not depend on `GET /v1/models` catalog discovery) and turns
off web search, auto-updates, telemetry, experiments, cross-session memory, and `.envrc` loading.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from .agent_program import AgentProgram
from .key_services import SERVICES, Action, Body, Grant
from .outside_agent import AgentPlan, Protocol

__all__ = ("PROGRAM", "plan")

_HOME: Final = "/tmp/agent"
_GROK_HOME: Final = f"{_HOME}/grok"
_ASK: Final = Action(
    "agent",
    "ask one model, which spends money",
    False,
    Body.AGENT,
    (("POST", ("v1", "responses")), ("POST", ("v1", "chat", "completions"))),
)
_ENVIRONMENT: Final = MappingProxyType({
    "HOME": _HOME,
    "GROK_HOME": _GROK_HOME,
    "TMPDIR": "/tmp/scratch",
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "GROK_DISABLE_AUTOUPDATER": "1",
    "GROK_TELEMETRY_ENABLED": "0",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "GROK_DISABLE_EXPERIMENTS": "1",
    "GROK_MEMORY": "0",
    "GROK_SANDBOX": "off",
    "GROK_TITLE_REFRESH": "0",
    "GROK_SUGGESTIONS_AI": "0",
    "GROK_DISABLE_ZDR_INCOMPATIBLE_TOOLS": "1",
})

PROGRAM: Final = AgentProgram.installed(
    "grok-build",
    "1.0.116",
    "xAI",
    "xAI Grok Build CLI (grok 1.0.116, in proof sandbox image)",
)


def _settings(model: str, origin: str) -> Mapping[str, str]:
    service = SERVICES["xai"]
    route = f"{origin}/{service.id}/v1"
    quoted_model = json.dumps(model)
    quoted_route = json.dumps(route)
    return MappingProxyType({
        f"{_GROK_HOME}/config.toml": f"""disable_web_search = true

[cli]
auto_update = false

[endpoints]
xai_api_base_url = {quoted_route}

[features]
telemetry = false
title_refresh = false
suggestions_ai = false

[telemetry]
otel_enabled = false
trace_upload = false

[diagnostics]
error_reporting = false

[experiments]
enabled = false

[memory]
enabled = false

[memory_v2]
enabled = false

[sandbox]
profile = "off"

[session]
load_envrc = false

[tools]
disable_zdr_incompatible_tools = true

[models]
default = {quoted_model}
allowed_models = [{quoted_model}]

[model.{quoted_model}]
model = {quoted_model}
base_url = {quoted_route}
env_key = "XAI_API_KEY"
api_backend = "responses"
""",
    })


def plan(program: AgentProgram, image: str, model: str) -> AgentPlan:
    """Raises PlanInvalid."""
    grant = Grant(SERVICES["xai"], _ASK, models=frozenset({model}))
    argv = (
        "/usr/local/bin/grok",
        "--no-auto-update",
        "--model",
        model,
        "--always-approve",
        "--permission-mode",
        "bypassPermissions",
        "--disable-web-search",
        "--no-memory",
        "--no-subagents",
        "--no-plan",
        "--sandbox",
        "off",
        "--output-format",
        "plain",
        "-p",
    )
    return AgentPlan(
        "Grok Build",
        program,
        image,
        model,
        grant,
        argv,
        _ENVIRONMENT,
        _settings,
        protocol=Protocol.STDIN_EXEC,
    )
