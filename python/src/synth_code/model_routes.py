"""The one list of selectable models and what each provider route is known to do (SUB-614).

Reads the document the runtime embeds (`schema/model_routes.json`, `src/model_routes.rs`), so
the adapters and both clients cannot disagree with it. A capability is supported, unsupported or
unknown. Callers handle all three: unknown never enables a feature and is never shown as
unsupported.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from types import MappingProxyType

from .model_catalog_schema import Modality, ReasoningEffort, SupportState

__all__ = ["CHATGPT", "Capability", "Efforts", "ModelRoute", "ProviderRoutes", "all_provider_routes", "model_route",
           "provider_routes"]

SCHEMA = "synth.model-routes.v1"
CHATGPT = "chatgpt-subscription"


@dataclass(frozen=True, slots=True)
class Capability:
    state: SupportState
    evidence: str


@dataclass(frozen=True, slots=True)
class Efforts:
    """The efforts a provider's requests may carry. `levels` is empty unless supported."""

    state: SupportState
    levels: tuple[ReasoningEffort, ...] = ()
    default: ReasoningEffort | None = None


@dataclass(frozen=True, slots=True)
class ModelRoute:
    id: str
    cache_preserving_effort_change: Capability
    reasoning_replay: Capability
    async_tool_calls: Capability
    persistent_reasoning: Capability


@dataclass(frozen=True, slots=True)
class ProviderRoutes:
    id: str
    default_model: str
    inputs: tuple[Modality, ...]  # what Synth Code can send, whatever a model itself reads
    efforts: Efforts
    models: Mapping[str, ModelRoute]


def _capability(raw: Mapping[str, str]) -> Capability:
    return Capability(state=SupportState(raw["state"]), evidence=raw["evidence"])


def _efforts(raw: Mapping[str, object]) -> Efforts:
    state = SupportState(raw["state"])
    if state is not SupportState.SUPPORTED:
        return Efforts(state)
    return Efforts(state, tuple(ReasoningEffort(level) for level in raw["levels"]), ReasoningEffort(raw["default"]))


def _model(raw: Mapping[str, object]) -> ModelRoute:
    capabilities = {name: _capability(value) for name, value in raw.items() if name != "id"}
    return ModelRoute(id=raw["id"], **capabilities)


def _load() -> Mapping[str, ProviderRoutes]:
    document = json.loads(files("synth_code").joinpath("schema/model_routes.json").read_text("utf-8"))
    if document["schema"] != SCHEMA:
        raise ValueError(f"model_routes_schema: {document['schema']}")
    return MappingProxyType({
        raw["id"]: ProviderRoutes(
            id=raw["id"],
            default_model=raw["default_model"],
            inputs=tuple(Modality(item) for item in raw["inputs"]),
            efforts=_efforts(raw["efforts"]),
            models=MappingProxyType({model["id"]: _model(model) for model in raw["models"]}),
        )
        for raw in document["providers"]
    })


_PROVIDERS = _load()


def all_provider_routes() -> tuple[ProviderRoutes, ...]:
    return tuple(_PROVIDERS.values())


def provider_routes(provider_id: str) -> ProviderRoutes | None:
    """The provider's routes, or None for one that offers no selectable model."""
    return _PROVIDERS.get(provider_id)


def model_route(provider_id: str, model_id: str) -> ModelRoute | None:
    routes = _PROVIDERS.get(provider_id)
    return None if routes is None else routes.models.get(model_id)
