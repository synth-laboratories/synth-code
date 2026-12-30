"""Mirror Code as an outside agent (SUB-1537): single-shot `mirror ... exec -` inside the pinned box image.

Mirror (`reflection-mirror` 0.1.4) is preinstalled in the pinned Docker proof sandbox image at `/usr/local/bin/mirror`
rather than unpacked from a separate archive. Mirror rejects `--api reflection --base-url <custom>`, so it speaks
`--api openai-chat-completions` pointed at `{origin}/reflection/openai/v1` and receives the per-run stand-in key in
`OPENROUTER_API_KEY` (the env var Mirror reads for that wire protocol, since `mirror exec` refuses `--api-key`). The
box is the only limit (`--approval-mode bypass`, `--no-update`, `--remote-endpoint ""`, pre-trusted `/work` config with
analytics off), and the key broker allows only `POST /openai/v1/chat/completions` to `api.reflection.ai` for the single
named model while enforcing `store: false` upstream.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from .agent_program import AgentProgram
from .key_services import SERVICES, Action, Body, Grant
from .outside_agent import ORIGIN, STAND_IN, AgentPlan, Protocol

__all__ = ("PROGRAM", "plan")

_HOME: Final = "/tmp/agent"
_WORK: Final = "/work"
_CONTEXT_WINDOW: Final = "256000"
_ASK: Final = Action("agent", "ask one model, which spends money", False, Body.AGENT, (("POST", ("openai", "v1", "chat", "completions")),))
_ENVIRONMENT: Final = MappingProxyType({
    "HOME": _HOME,
    "TMPDIR": "/tmp/scratch",
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "MIRROR_REMOTE_ENDPOINT": "",
    "OPENROUTER_BASE_URL": f"{ORIGIN}/reflection/openai/v1",
    "OPENROUTER_API_KEY": STAND_IN,
})
_CONFIG: Final = (
    json.dumps(
        {
            "usage_warning_acknowledged": True,
            "trusted_directories": [_WORK],
            "analytics": False,
        },
        indent=2,
    )
    + "\n"
)
_FILES: Final[Mapping[str, str]] = MappingProxyType({f"{_HOME}/.mirror/config.json": _CONFIG})

PROGRAM: Final = AgentProgram.installed(
    "mirror",
    "0.1.4",
    "Reflection AI",
    "PyPI reflection-mirror 0.1.4 (in proof sandbox image)",
)


def _settings(_model: str, _origin: str) -> Mapping[str, str]:
    return _FILES


def plan(program: AgentProgram, image: str, model: str) -> AgentPlan:
    """Raises PlanInvalid."""
    grant = Grant(SERVICES["reflection"], _ASK, models=frozenset({model}))
    argv = (
        "/usr/local/bin/mirror",
        "--no-update",
        "--api",
        "openai-chat-completions",
        "--base-url",
        f"{ORIGIN}/reflection/openai/v1",
        "--model",
        model,
        "--context-window",
        _CONTEXT_WINDOW,
        "--approval-mode",
        "bypass",
        "--remote-endpoint",
        "",
        "exec",
        "-",
    )
    return AgentPlan("Mirror", program, image, model, grant, argv, _ENVIRONMENT, _settings, protocol=Protocol.STDIN_EXEC)
