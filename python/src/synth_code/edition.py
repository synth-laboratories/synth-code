"""The runtime edition the attached terminal presents.

The Rust runtime announces its edition in the ``initialize`` reply. A runtime that predates
the field is the full beta edition, so an absent field keeps today's behaviour. A present
but unknown value is refused: the terminal never guesses which surfaces a runtime offers.
"""

from __future__ import annotations

import os
import re
from enum import StrEnum
from importlib import import_module
from importlib.util import find_spec
from types import ModuleType

__all__ = [
    "BETA_ENV_SWITCHES",
    "BUILD_EDITION",
    "EDITION_FIELD",
    "FEATURE_MODULES",
    "FEATURE_SKILL_ACTIONS",
    "PUBLIC_HIDDEN_COMMANDS",
    "Edition",
    "EditionUnavailable",
    "AutoApproveUnavailable",
    "auto_approve_available",
    "EditionUnknown",
    "Feature",
    "QUALIFY_TWIN_MARKER",
    "QUALIFY_TWIN_MARKER_VALUE",
    "QUALIFY_TWIN_SHOAL_ORIGIN",
    "QualificationTwinRefused",
    "command_available",
    "edition_from_initialize",
    "feature_available",
    "beta_env",
    "qualification_shoal_origin",
    "require_feature",
    "require_skill_action",
    "side_agents_available",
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
        "SYNTH_CODE_FIXTURE",
        "SYNTH_CODE_SHOAL_ORIGIN",
        "SYNTH_CODE_INFERENCE_SESSION",
        "SYNTH_CODE_INFERENCE_GRANT_FILE",
        "SYNTH_CODE_INFERENCE_CHECKPOINT",
        "SYNTH_CODE_CUSTOMER_KEY",
        "SYNTH_CODE_ORG",
        # Synth SDK origin and credential-file overrides (synth_authority.for_build).
        "SYNTH_API_BASE_URL",
        "SYNTH_OAUTH_BASE_URL",
        "SYNTH_AUTH_FILE",
    }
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

    RESEARCH = "research"
    CAMPAIGN = "campaign"
    ITERATION = "iteration"
    HOSTED_SERVICES = "hosted_services"
    HOSTED_ARTIFACTS = "hosted_artifacts"
    INDEX = "index"
    MULTI_AGENT = "multi_agent"
    PLUGINS = "plugins"


# The only place the terminal names a module the public export excludes. Every use goes
# through require_feature, so the export refuses with a typed error, never ImportError.
FEATURE_MODULES: dict[Feature, str] = {
    Feature.RESEARCH: f"{__package__}.research_cli",
    Feature.CAMPAIGN: f"{__package__}.campaign",
    Feature.ITERATION: f"{__package__}.iteration",
    Feature.HOSTED_SERVICES: f"{__package__}.services",
    Feature.HOSTED_ARTIFACTS: f"{__package__}.artifacts",
    Feature.INDEX: f"{__package__}.index",
    # Delegated and side agents: the subagents pack is their surface (spawn, close, the
    # subagent-delegation guide); the public export omits it (§7 decision 2).
    Feature.MULTI_AGENT: "synth_code_plugins.subagents",
    # This capability gates persistent skill pins, which use the beta-only native
    # `skills` capability. Public bundled source packs do not grant skill-pin writes.
    Feature.PLUGINS: "synth_code_plugins.hillclimb",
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


def feature_available(feature: Feature) -> bool:
    """True only in the beta build, and only where the feature's module ships.

    The public wheel is the beta tree with ``BUILD_EDITION`` rewritten (scripts/package.py),
    so a beta-only module can be present on disk there; its presence never enables it.
    """
    if BUILD_EDITION is not Edition.BETA:
        return False
    return find_spec(FEATURE_MODULES[feature]) is not None


def require_feature(feature: Feature) -> ModuleType:
    """Import the feature's module, or refuse typed when this edition omits it.

    Only absence maps to the refusal: a failure inside a shipped module still raises.
    """
    if not feature_available(feature):
        raise EditionUnavailable(feature)
    return import_module(FEATURE_MODULES[feature])


# Commands whose runtime surfaces the single-agent public edition refuses: delegated and
# side agents, research and experiment views, and notebook publication.
PUBLIC_HIDDEN_COMMANDS = frozenset(
    {
        "subagents",
        "sideagents",
        "yolo",
        "mcp",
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
        "publish",
    }
)


# CLI commands that exist only where their feature is available. Elsewhere the CLI does
# not register them, so help never names them, and an invocation refuses typed
# (edition_unavailable) before any of the feature's modules is imported.
FEATURE_COMMANDS: dict[str, Feature] = {
    "swarm-start": Feature.HOSTED_SERVICES,
    "publish": Feature.HOSTED_ARTIFACTS,
    "artifact": Feature.HOSTED_ARTIFACTS,
    "share": Feature.HOSTED_ARTIFACTS,
    "unshare": Feature.HOSTED_ARTIFACTS,
    "swarm-file": Feature.HOSTED_SERVICES,
    "swarm-result": Feature.HOSTED_SERVICES,
    "index": Feature.INDEX,
    "iterate": Feature.ITERATION,
    "spawn": Feature.MULTI_AGENT,
    "close": Feature.MULTI_AGENT,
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


def command_available(name: str, edition: Edition) -> bool:
    return edition is not Edition.PUBLIC or name not in PUBLIC_HIDDEN_COMMANDS


def side_agents_available(edition: Edition) -> bool:
    """Side-agent panels require beta code and a beta runtime."""
    return BUILD_EDITION is Edition.BETA and edition == Edition.BETA
