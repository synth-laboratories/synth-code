"""The runtime edition the attached terminal presents.

The Rust runtime announces its edition in the ``initialize`` reply. A runtime that predates
the field is the full beta edition, so an absent field keeps today's behaviour. A present
but unknown value is refused: the terminal never guesses which surfaces a runtime offers.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from enum import StrEnum
from importlib import import_module
from importlib.util import find_spec
from types import MappingProxyType, ModuleType

__all__ = [
    "BETA_ENV_SWITCHES",
    "BUILD_EDITION",
    "EDITION_FIELD",
    "FEATURE_MODULES",
    "FEATURE_SKILL_ACTIONS",
    "HILLCLIMB_AR_PANELS",
    "MCP_APPROVALS",
    "PUBLIC_FEATURE_SLASH_COMMANDS",
    "PUBLIC_HIDDEN_COMMANDS",
    "PUBLIC_PACK_COMMANDS",
    "QUALIFY_TWIN_MARKER",
    "QUALIFY_TWIN_MARKER_VALUE",
    "QUALIFY_TWIN_SHOAL_ORIGIN",
    "USEFULNESS_MEASUREMENT",
    "AutoApproveUnavailable",
    "Edition",
    "EditionUnavailable",
    "EditionUnknown",
    "Feature",
    "HillclimbArPanels",
    "McpApprovals",
    "Offer",
    "QualificationTwinRefused",
    "SubagentsPack",
    "auto_approve_available",
    "beta_env",
    "command_available",
    "edition_from_initialize",
    "feature_available",
    "offered",
    "provider_environment",
    "qualification_shoal_origin",
    "require_feature",
    "require_skill_action",
    "side_agents_available",
    "side_agents_shipped",
]

EDITION_FIELD = "edition"


class Edition(StrEnum):
    BETA = "beta"
    PUBLIC = "public"


# The edition this Python tree was built as. The public export rewrites this one line
# (export/public-manifest.toml [[rewrite]]); every beta-only switch below keys off it.
BUILD_EDITION = Edition.PUBLIC

# Test and internal environment switches. The beta build honours them; the public build
# never reads them. The one plaintext origin either build accepts is the qualification
# twin below: loopback 127.0.0.1 only, and only with the harness's explicit marker.
BETA_ENV_SWITCHES = frozenset(
    {
        "MORPH_BASE_URL",
        "SYNTH_CODE_FIXTURE",
        "SYNTH_CODE_RELEASES",
        "SYNTH_CODE_SHOAL_ORIGIN",
        "SYNTH_CODE_INFERENCE_SESSION",
        "SYNTH_CODE_INFERENCE_GRANT_FILE",
        # Parent key that mints one approved Hillclimb launch's scoped grant (launch_grant.py).
        "SYNTH_CODE_SHOAL_PARENT_KEY_FILE",
        "SYNTH_CODE_INFERENCE_CHECKPOINT",
        "SYNTH_CODE_INFERENCE_EFFORT",
        "SYNTH_CODE_CUSTOMER_KEY",
        "SYNTH_CODE_SWARMS_FIXTURE_ORIGIN",
        "SYNTH_CODE_HOSTED_ROUTE",
        "SYNTH_CODE_ORG",
        # Synth SDK origin and credential-file overrides (synth_authority.for_build).
        "SYNTH_API_BASE_URL",
        "SYNTH_OAUTH_BASE_URL",
        "SYNTH_AUTH_FILE",
    }
)


def provider_environment(env: Mapping[str, str]) -> Mapping[str, str]:
    """Filter inherited notebook credentials before probing or spawning a provider."""
    if BUILD_EDITION is Edition.BETA:
        return env
    return {key: env[key] for key in env if key not in BETA_ENV_SWITCHES}

# Notebook account lookup and bundled MCP commands use this same build-time selection.
# A public parent must not pass a beta account override, even to an older installed command.
_BETA_ACCOUNT_OVERRIDES = (
    "SYNTH_API_BASE_URL", "SYNTH_AUTH_FILE", "SYNTH_CODE_ORG", "SYNTH_OAUTH_BASE_URL",
)
ACCOUNT_ENVIRONMENT = (
    *(_BETA_ACCOUNT_OVERRIDES if BUILD_EDITION is Edition.BETA else ()),
    "XDG_CONFIG_HOME",
    "SSL_CERT_DIR", "SSL_CERT_FILE", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy",
)


def beta_env(name: str, default: str | None = None) -> str | None:
    """Read a beta-only switch; the public build ignores it and returns ``default``."""
    if name not in BETA_ENV_SWITCHES:
        raise KeyError(f"beta_env_unknown_switch: {name}")
    if BUILD_EDITION is not Edition.BETA:
        return default
    return os.environ.get(name, default)


# Qualification twin (TEMPER_TOOL_LOOP.md §9): scripts/qualify.py points the installed public
# wheel at a loopback Shoal. The provider runs under `python -I`, so the seam is two plain
# environment variables the runtime passes through; both must be set, the marker to its one
# exact value. The origin is exactly http://127.0.0.1:<port>; the token is "fixture-only".
QUALIFY_TWIN_MARKER = "SYNTH_QUALIFY_TWIN"
QUALIFY_TWIN_MARKER_VALUE = "loopback-shoal-v1"
QUALIFY_TWIN_SHOAL_ORIGIN = "SYNTH_QUALIFY_SHOAL_ORIGIN"
_LOOPBACK_ORIGIN = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})")


class QualificationTwinRefused(ValueError):
    """The qualification-twin Shoal origin is set but the seam's conditions do not hold.

    The message names the failed check only, never the configured value: a refused origin
    may carry userinfo.
    """

    code = "qualification_twin_refused"
    stage = "shoal_origin"

    def __init__(self, failed_check: str) -> None:
        self.failed_check = failed_check
        super().__init__(
            f"{self.code} service=synth-code stage={self.stage} failed_check={failed_check}: "
            f"{QUALIFY_TWIN_SHOAL_ORIGIN} is set but the qualification twin is not enabled"
        )


def qualification_shoal_origin() -> str | None:
    """The loopback Shoal origin the qualify harness set, or ``None`` when it set none.

    Absent origin: ``None``, so production resolution is unchanged. Present origin: it is
    honoured only with the exact marker and only as ``http://127.0.0.1:<1..65535>``; anything
    else refuses typed and never falls through to production.
    """
    origin = os.environ.get(QUALIFY_TWIN_SHOAL_ORIGIN)
    if origin is None:
        return None
    if os.environ.get(QUALIFY_TWIN_MARKER) != QUALIFY_TWIN_MARKER_VALUE:
        raise QualificationTwinRefused("qualification_marker")
    match = _LOOPBACK_ORIGIN.fullmatch(origin)
    if match is None or int(match.group(1)) > 65535:
        raise QualificationTwinRefused("loopback_http_origin")
    return origin


class EditionUnknown(ValueError):
    """The runtime's initialize reply names an edition this terminal does not know."""

    code = "edition_unknown"
    stage = "initialize"
    failed_check = "edition_in_known_set"

    def __init__(self, actual: object) -> None:
        self.actual = actual
        self.expected = tuple(edition.value for edition in Edition)
        super().__init__(
            f"{self.code}: runtime edition {actual!r} is not one of {', '.join(self.expected)}"
        )


class Feature(StrEnum):
    """Beta-only surfaces whose modules the public export omits."""

    FEEDBACK = "feedback"
    RESEARCH = "research"
    NOTEBOOK = "notebook"
    REVIEW_WORKFLOW = "review_workflow"
    CAMPAIGN = "campaign"
    ITERATION = "iteration"
    HOSTED_SERVICES = "hosted_services"
    HOSTED_ARTIFACTS = "hosted_artifacts"
    INDEX = "index"
    INDEX_TOOLS = "index_tools"  # Synth Index for agents: the pack and its bundled server
    MULTI_AGENT = "multi_agent"
    PLUGINS = "plugins"
    MEMORY = "memory"
    MCP = "mcp"  # lane:mcphost
    SIDE_AGENTS_MCP = "side_agents_mcp"
    REX_REMOTE = "rex_remote"  # Rex on another computer; SUB-450 holds it


# The only place the terminal names a module the public export excludes. Every use goes
# through require_feature, so the export refuses with a typed error, never ImportError.
FEATURE_MODULES: dict[Feature, str] = {
    Feature.FEEDBACK: f"{__package__}.feedback",
    Feature.RESEARCH: f"{__package__}.research_cli",
    Feature.NOTEBOOK: f"{__package__}.notebook_navigation",
    Feature.REVIEW_WORKFLOW: f"{__package__}.review_workflow",
    Feature.CAMPAIGN: f"{__package__}.campaign",
    Feature.ITERATION: f"{__package__}.iteration",
    Feature.HOSTED_SERVICES: f"{__package__}.services",
    Feature.HOSTED_ARTIFACTS: f"{__package__}.artifacts",
    Feature.INDEX: f"{__package__}.index",
    Feature.INDEX_TOOLS: "synth_code_plugins.synth_index",
    # Delegated and side agents: the subagents pack is their surface (spawn, close, the
    # subagent-delegation guide, the side-agent panels). Public from v0.0.3 (SYN-6299), where
    # the runtime still admits them only for a run whose profile sets "subagents": "on".
    Feature.MULTI_AGENT: "synth_code_plugins.subagents",
    # This capability gates persistent skill pins, which use the beta-only native
    # `skills` capability. Public bundled source packs do not grant skill-pin writes.
    Feature.PLUGINS: "synth_code_plugins.hillclimb",
    # Memory v0.1 (SYN-6247): local memory plus the Pressure and Tanha packs' CLIs.
    Feature.MEMORY: f"{__package__}.memory",
    Feature.MCP: f"{__package__}.mcp_host",  # lane:mcphost
    Feature.SIDE_AGENTS_MCP: f"{__package__}.side_agents_mcp",
    Feature.REX_REMOTE: f"{__package__}.rex_remote",
}


class EditionUnavailable(RuntimeError):
    """This edition does not ship the feature the caller asked for."""

    code = "edition_unavailable"
    stage = "feature_gate"
    failed_check = "feature_module_shipped"

    def __init__(self, feature: Feature) -> None:
        self.feature = feature
        self.module = FEATURE_MODULES[feature]
        super().__init__(
            f"{self.code}: {feature.value} is not part of this Synth Code edition"
        )


# Features the public build enables too. Hosted artifacts, memory and the subagents pack are
# public from v0.0.3 (SYN-6284, SYN-6247, SYN-6299); voluntary feedback is public from v0.0.6
# (SYN-6739); the Swarms surface (HOSTED_SERVICES) stays beta-only. Release-scoped lines are
# tagged with their release feature: the public export removes a tagged line when the release
# scope (beta release/v<version>.toml) drops the feature, so its commands are absent and refuse
# typed.
PUBLIC_FEATURES: frozenset[Feature] = frozenset(
    {
        Feature.FEEDBACK,
        Feature.HOSTED_ARTIFACTS,  # release:artifactory
        Feature.MEMORY,  # release:memory
        Feature.MULTI_AGENT,  # release:subagents
        Feature.MCP,  # release:mcp
        Feature.SIDE_AGENTS_MCP,  # release:side_agents_mcp
        Feature.REVIEW_WORKFLOW,  # release:review_workflow
        Feature.NOTEBOOK,  # release:notebook
    }
)


def feature_available(feature: Feature) -> bool:
    """True where this build's edition enables the feature and its module ships.

    The public wheel is the beta tree with ``BUILD_EDITION`` rewritten (scripts/package.py),
    so a beta-only module can be present on disk there; its presence never enables it.
    Only ``PUBLIC_FEATURES`` are enabled in the public build.
    """
    if BUILD_EDITION is not Edition.BETA and feature not in PUBLIC_FEATURES:
        return False
    try:
        return find_spec(FEATURE_MODULES[feature]) is not None
    except ModuleNotFoundError:
        return False  # The package around it is not installed here either.


def require_feature(feature: Feature) -> ModuleType:
    """Import the feature's module, or refuse typed when this edition omits it.

    Only absence maps to the refusal: a failure inside a shipped module still raises.
    """
    if not feature_available(feature):
        raise EditionUnavailable(feature)
    return import_module(FEATURE_MODULES[feature])


# Commands whose runtime surfaces the public edition refuses: research and experiment views.
# Notebook publication is public from v0.0.3. The side-agent commands below are hidden too
# unless this build ships the subagents pack (PUBLIC_PACK_COMMANDS).
PUBLIC_HIDDEN_COMMANDS = frozenset(
    {
        "subagents",
        "sideagents",
        "manager",
        "yolo",
        "auto-allow",
        "throttle",
        "thread",
        "sidebar",
        "agents",
        "grade",
        "constraint",
        "explain",
        "recommend",
        "preference",
        "choose",
        "study",
        "trial",
        "panel",
        "notebook",
        "graph",
    }
)


# CLI commands that exist only where their feature is available. Elsewhere the CLI does
# not register them, so help never names them, and an invocation refuses typed
# (edition_unavailable) before any of the feature's modules is imported.
FEATURE_COMMANDS: dict[str, Feature] = {
    "feedback": Feature.FEEDBACK,
    "notebook": Feature.NOTEBOOK,
    "swarm-start": Feature.HOSTED_SERVICES,
    "review-workflow": Feature.REVIEW_WORKFLOW,
    "review-selection": Feature.REVIEW_WORKFLOW,
    "publish": Feature.HOSTED_ARTIFACTS,
    "pin": Feature.HOSTED_ARTIFACTS,
    "artifact": Feature.HOSTED_ARTIFACTS,
    "share": Feature.HOSTED_ARTIFACTS,
    "unshare": Feature.HOSTED_ARTIFACTS,
    "archive-artifact": Feature.HOSTED_ARTIFACTS,
    "restore-artifact": Feature.HOSTED_ARTIFACTS,
    "swarm-file": Feature.HOSTED_SERVICES,
    "swarm-result": Feature.HOSTED_SERVICES,
    "index": Feature.INDEX,
    "iterate": Feature.ITERATION,
    "spawn": Feature.MULTI_AGENT,
    "close": Feature.MULTI_AGENT,
    "memory": Feature.MEMORY,
    "pressure": Feature.MEMORY,
    "tanha": Feature.MEMORY,
    "mcp": Feature.MCP,  # lane:mcphost
    "mcp-events": Feature.MCP,  # lane:mcphost
    "chq": Feature.MCP,  # lane:mcphost
    "desktop": Feature.SIDE_AGENTS_MCP,
    "side-angel": Feature.SIDE_AGENTS_MCP,
    "serve-mcp": Feature.SIDE_AGENTS_MCP,
    "verify-draft": Feature.SIDE_AGENTS_MCP,
}

# `skill` actions that exist only where their feature is available: help and completions
# omit them elsewhere, and an invocation refuses typed (edition_unavailable) before the
# runtime is asked.
FEATURE_SKILL_ACTIONS: dict[str, Feature] = {
    "pin": Feature.PLUGINS,
    "unpin": Feature.PLUGINS,
}


# `job` actions that exist only where their feature is available. Detached Rex jobs
# (launch, harbor, modal-attach, modal-logs and their status/stop/observe/follow
# lifecycle) are public v0.0.2 (SYN-6289); `rex-view` jobs are stopped and read through
# them. `record` and `snapshot` write research experiment observations into the run
# journal, so they stay research-only.
FEATURE_JOB_ACTIONS: dict[str, Feature] = {
    "record": Feature.RESEARCH,
    "snapshot": Feature.RESEARCH,
}


# `rex-view` actions that reach a Rex server on another computer. Omitted and refused the same way.
FEATURE_REX_VIEW_ACTIONS: dict[str, Feature] = {
    "remote-canvas": Feature.REX_REMOTE,
    "remote-tunnel": Feature.REX_REMOTE,
}


def require_rex_view_action(verb: str | None) -> None:
    """Refuse typed (edition_unavailable) a remote `rex-view` action this edition omits."""
    feature = None if verb is None else FEATURE_REX_VIEW_ACTIONS.get(verb)
    if feature is not None and not feature_available(feature):
        raise EditionUnavailable(feature)


def require_job_action(verb: str) -> None:
    """Refuse typed when this edition omits the feature a `job` action needs."""
    feature = FEATURE_JOB_ACTIONS.get(verb)
    if feature is not None and not feature_available(feature):
        raise EditionUnavailable(feature)


def require_skill_action(verb: str) -> None:
    """Refuse typed when this edition omits the feature a `skill` action needs."""
    feature = FEATURE_SKILL_ACTIONS.get(verb)
    if feature is not None and not feature_available(feature):
        raise EditionUnavailable(feature)


def edition_from_initialize(metadata: dict) -> Edition:
    """Read the edition capability from an initialize reply; absent means beta."""
    if EDITION_FIELD not in metadata:
        return Edition.BETA
    value = metadata[EDITION_FIELD]
    if not isinstance(value, str):
        raise EditionUnknown(value)
    try:
        return Edition(value)
    except ValueError as error:
        raise EditionUnknown(value) from error


class AutoApproveUnavailable(ValueError):
    """Public v0.0.1 has no auto-approve: every write needs an owner decision."""

    code = "edition_unavailable"
    stage = "feature_gate"

    def __init__(self) -> None:
        super().__init__(
            f"{self.code}: auto-approve (YOLO) is not part of this Synth Code edition"
        )


def auto_approve_available(edition: Edition) -> bool:
    return edition is not Edition.PUBLIC


class Offer(StrEnum):
    """Which builds offer a feature whose place in the public edition is the owner's to decide."""

    SOURCE_EDITION = "source_edition"
    EVERY_EDITION = "every_edition"


# Off in the public edition until the owner decides whether it belongs there (SUB-303).
USEFULNESS_MEASUREMENT = Offer.SOURCE_EDITION


def offered(offer: Offer, edition: Edition) -> bool:
    return offer is Offer.EVERY_EDITION or edition is Edition.BETA


class McpApprovals(StrEnum):
    """Whether programs connected over MCP may approve what a run's agent asks for."""

    ON = "on"
    OFF = "off"


# What holds for a run until its person chooses (`mcp_answers`).
MCP_APPROVALS: Mapping[Edition, McpApprovals] = MappingProxyType(
    {Edition.BETA: McpApprovals.ON, Edition.PUBLIC: McpApprovals.OFF}
)


# The side-agent panel commands. The public edition shows them only for a run whose profile
# turns the subagents pack on, in a build that ships it (SYN-6299); with the pack off the run
# is single-agent and its runtime refuses delegation and the Advisor with
# `plugin_unavailable:subagents`, naming the profile switch.
PUBLIC_PACK_COMMANDS = frozenset({"subagents", "sideagents", "agents", "manager"})

# The profile field the runtime validates as the subagents pack switch (src/profiles.rs).
SUBAGENTS_PROFILE_FIELD = "subagents"


class SubagentsPack(StrEnum):
    """The run's `subagents` pack switch, read from the active profile the runtime journals
    (`profile.active`). An absent profile or field is off: the runtime's default."""

    OFF = "off"
    ON = "on"

    @classmethod
    def of(cls, profile: Mapping | None) -> SubagentsPack:
        if isinstance(profile, Mapping) and profile.get(SUBAGENTS_PROFILE_FIELD) == cls.ON.value:
            return cls.ON
        return cls.OFF


# The Hillclimb AR panels (AR single, AR swarm, Temper strip and watchers, AR summary and
# lanes) stayed out of v0.0.3 (owner ruling 12-07) and ship in every release after it. With the
# switch off a build neither lists, renders, nor attaches them. A code constant, not an env or
# profile switch. Tests pass the value as a typed argument (`synth_code_plugins.hillclimb.build_pack`).
class HillclimbArPanels(StrEnum):
    OFF = "off"
    ON = "on"


HILLCLIMB_AR_PANELS = HillclimbArPanels.ON

# Slash commands the public edition shows only where their release feature ships: a release
# scope that drops the feature removes its PUBLIC_FEATURES line, which hides the command.
PUBLIC_FEATURE_SLASH_COMMANDS: dict[str, Feature] = {
    "angel": Feature.SIDE_AGENTS_MCP,
    "keys": Feature.SIDE_AGENTS_MCP,
    "plugins": Feature.SIDE_AGENTS_MCP,
    "experimental": Feature.SIDE_AGENTS_MCP,
    "events": Feature.MCP,
    "feedback": Feature.FEEDBACK,
    "mcp": Feature.MCP,
    "memory": Feature.MEMORY,
    "notebook": Feature.NOTEBOOK,  # release:notebook
    "save-workflow": Feature.REVIEW_WORKFLOW,
    "workflow": Feature.REVIEW_WORKFLOW,
}


def command_available(name: str, edition: Edition, pack: SubagentsPack = SubagentsPack.OFF) -> bool:
    if edition is not Edition.PUBLIC:
        return True
    if name in PUBLIC_PACK_COMMANDS:
        return side_agents_available(edition, pack)
    if name in PUBLIC_FEATURE_SLASH_COMMANDS:
        return feature_available(PUBLIC_FEATURE_SLASH_COMMANDS[name])
    return name not in PUBLIC_HIDDEN_COMMANDS


def side_agents_shipped(edition: Edition) -> bool:
    """Whether this build and runtime can show side agents for some run: beta code with a beta
    runtime, or a public build that ships the subagents pack with a public runtime."""
    if edition == Edition.BETA:
        return BUILD_EDITION is Edition.BETA
    return edition == Edition.PUBLIC and feature_available(Feature.MULTI_AGENT)


def side_agents_available(edition: Edition, pack: SubagentsPack = SubagentsPack.OFF) -> bool:
    """Side-agent panels and commands for this run. Beta: always (beta code, beta runtime).
    Public (v0.0.3, SYN-6299): only where the pack ships and the run's profile turns it on."""
    if edition == Edition.BETA:
        return side_agents_shipped(edition)
    return side_agents_shipped(edition) and pack is SubagentsPack.ON
