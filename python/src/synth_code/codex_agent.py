"""Codex as an outside agent (SUB-1537): its app server over standard input and output, with an API key.

A ChatGPT sign-in is never used: OpenAI does not permit it for this. Codex has its own sandbox and asks before some
commands, but not before all, and the setting that asked before each is gone (0.177.4 refuses `untrusted`). So both are
off, and the box is the limit. Search at OpenAI is off here, and the broker refuses it if Codex asks all the same.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from .agent_program import AgentProgram
from .box_way import PROGRAM
from .key_services import SERVICES, Action, Body, Grant
from .outside_agent import AgentPlan

__all__ = ("plan",)

# Its requests and settings were read for the version in `schema/agent_programs.json`. Read a new one before that changes.
# It also sends `x-openai-internal-codex-responses-lite`, which the broker drops. Whether OpenAI answers without it was not tried.
_HOME: Final = "/tmp/agent"
_ASK: Final = Action("agent", "ask one model, which spends money", False, Body.AGENT, (("POST", ("v1", "responses")),))
_ENVIRONMENT: Final = MappingProxyType({
    "HOME": _HOME, "CODEX_HOME": f"{_HOME}/codex",
    # Codex does not make its helper programs in a home that lies in the temporary folder.
    "TMPDIR": "/tmp/scratch", "PATH": f"{PROGRAM}/codex-path:/usr/local/bin:/usr/bin:/bin",
})
# What reaches past the box, asks for more programs, or remembers across sessions.
_OFF: Final = ("apps", "plugins", "remote_plugin", "plugin_sharing", "hooks", "memories", "goals", "image_generation", "tool_suggest",
               "browser_use", "browser_use_external", "computer_use", "in_app_browser", "skill_mcp_dependency_install",
               "workspace_dependencies", "enable_request_compression")


def _settings(model: str, origin: str) -> Mapping[str, str]:
    service = SERVICES["openai"]
    route = f"{origin}/{service.id}/v1"
    return MappingProxyType({f"{_ENVIRONMENT['CODEX_HOME']}/config.toml": f"""model = {json.dumps(model)}
model_provider = "synth-code"
web_search = "disabled"
approval_policy = "never"
sandbox_mode = "danger-full-access"
check_for_update_on_startup = false
forced_login_method = "api"

[analytics]
enabled = false

[history]
persistence = "none"

[agents]
enabled = false

[model_providers.synth-code]
name = "Synth Code"
base_url = {json.dumps(route)}
env_key = "OPENAI_API_KEY"
wire_api = "responses"

[features]
{"".join(f"{name} = false{chr(10)}" for name in _OFF)}"""})


def plan(program: AgentProgram, image: str, model: str) -> AgentPlan:
    """Raises PlanInvalid."""
    grant = Grant(SERVICES["openai"], _ASK, models=frozenset({model}))
    return AgentPlan("Codex", program, image, model, grant, (f"{PROGRAM}/bin/codex", "app-server"), _ENVIRONMENT, _settings)
