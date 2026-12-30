"""Read a provider's model list into the rows the runtime records (SUB-611, SUB-614).

One decoder per provider reply. A field the provider did not send stays None, and a value this
version does not know is dropped: an unknown ability enables nothing.
"""

from __future__ import annotations

import re
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import TypeVar

from .limits import LIMITS
from .model_catalog_schema import AvailabilityReason, FundingSource, Modality, ReasoningEffort
from .model_catalog_types import PriceUnits

__all__ = ["InvalidList", "Listed", "ListedEfforts", "chatgpt_rows", "eligibility_rows", "openai_rows", "synth_rows"]

_Known = TypeVar("_Known", bound=StrEnum)
# Shoal's own words for who pays, beside the contract's.
_SYNTH_FUNDING = {"free": FundingSource.SYNTH_FREE, "allowance": FundingSource.SYNTH_ALLOWANCE,
                  "paid": FundingSource.SYNTH_PAID}
# The rows the ChatGPT list marks for display; it also names models no picker should offer.
_CHATGPT_LISTED = "list"
_PRICE_UNIT = "per_1m_tokens"
_WORD = re.compile(r"[^a-z]+")
_OTHER_KINDS = frozenset({
    "apply", "asr", "audio", "embed", "embedding", "embeddings", "grep", "guard", "image", "moderation", "ocr",
    "rerank", "reranker", "reranking", "speech", "transcribe", "transcription", "tts", "video", "whisper",
})
# Morph's Fast Apply models. They merge an edit into a file and take no tools, and their names do not say so.
_FILE_EDITORS = frozenset({"auto", "morph-v3-fast", "morph-v3-large"})


class InvalidList(ValueError):
    """The reply is not a model list this version can read."""


@dataclass(frozen=True, slots=True)
class ListedEfforts:
    levels: tuple[ReasoningEffort, ...]
    default: ReasoningEffort | None


@dataclass(frozen=True, slots=True)
class Listed:
    """One model as the provider reported it to the account."""

    id: str
    availability: AvailabilityReason
    funding: FundingSource = FundingSource.UNKNOWN
    display_name: str | None = None
    efforts: ListedEfforts | None = None
    inputs: tuple[Modality, ...] | None = None
    context_tokens: int | None = None
    price: PriceUnits | None = None

    def to_wire(self) -> dict[str, object]:
        efforts = self.efforts
        return {
            "id": self.id,
            "availability": self.availability.value,
            "funding": self.funding.value,
            "display_name": self.display_name,
            "efforts": None if efforts is None else {
                "levels": [level.value for level in efforts.levels],
                "default": None if efforts.default is None else efforts.default.value,
            },
            "inputs": None if self.inputs is None else [item.value for item in self.inputs],
            "context_tokens": self.context_tokens,
            "price": None if self.price is None else self.price.to_payload(),
        }


def _known(kind: type[_Known], raw: object) -> _Known | None:
    return kind(raw) if isinstance(raw, str) and raw in kind._value2member_map_ else None


def _all_known(kind: type[_Known], raw: object) -> tuple[_Known, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise InvalidList(f"{kind.__name__} is not a list")
    known = (_known(kind, item) for item in raw)
    return tuple(dict.fromkeys(item for item in known if item is not None))


def _text(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip() or not raw.isprintable():
        return None
    return raw.strip()[:LIMITS.core_eligibility_model_chars_max]


def _count(raw: object) -> int | None:
    return raw if type(raw) is int and raw > 0 else None


def _efforts(levels: tuple[ReasoningEffort, ...] | None, default: object) -> ListedEfforts | None:
    if levels is None:
        return None
    preferred = _known(ReasoningEffort, default)
    return ListedEfforts(levels, preferred if preferred in levels else None)


def _identity(row: Mapping[str, object], field: str) -> str:
    identity = row.get(field)
    if _text(identity) != identity:
        raise InvalidList(f"a row has no usable {field}")
    return identity


def _rows(payload: object, field: str) -> list[Mapping[str, object]]:
    rows = payload.get(field) if isinstance(payload, Mapping) else None
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        raise InvalidList(f"no list of rows under {field}")
    return rows


def _unique(models: Iterable[Listed]) -> tuple[Listed, ...]:
    listed = tuple(models)
    if not listed or len({model.id for model in listed}) != len(listed):
        raise InvalidList("no models, or one named twice")
    return listed


def _micros(raw: object) -> int | None:
    """Shoal writes a rate as a decimal string of dollars. Absent is not zero."""
    if raw is None:
        return None
    try:
        rate = Decimal(raw) if isinstance(raw, str) else Decimal("NaN")
    except InvalidOperation as error:
        raise InvalidList("price_units") from error
    if not rate.is_finite() or rate < 0:
        raise InvalidList("price_units")
    return int(rate * 1_000_000)


def _price(raw: object) -> PriceUnits | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or raw.get("unit") != _PRICE_UNIT or raw.get("currency") != "USD":
        raise InvalidList("price_units")
    return PriceUnits(
        unit=_PRICE_UNIT,
        input_micros_per_unit=_micros(raw.get("input")),
        output_micros_per_unit=_micros(raw.get("output")),
        cached_input_micros_per_unit=_micros(raw.get("cached_input")),
    )


def _synth_availability(row: Mapping[str, object]) -> AvailabilityReason:
    details = row.get("shoal")
    health = details.get("availability") if isinstance(details, Mapping) else None
    served = health.get("state") if isinstance(health, Mapping) else None
    # The account's own answer when Shoal gives one; the model's health is the older field.
    state = _known(AvailabilityReason, row.get("availability_state", served))
    if state is not AvailabilityReason.AVAILABLE:
        return state or AvailabilityReason.UNAVAILABLE
    actions = row.get("allowed_actions")
    permitted = actions is None or (isinstance(actions, list) and "dispatch" in actions)
    qualified = isinstance(details, Mapping) and details.get("qualified") is True
    return state if qualified and served == state and permitted else AvailabilityReason.UNAVAILABLE


def synth_rows(payload: object, funding: FundingSource) -> tuple[Listed, ...]:
    """Shoal `/v1/models`. `funding` is what the account's session says, when a row does not."""
    def read(row: Mapping[str, object]) -> Listed:
        raw = row.get("funding_source")
        stated = _SYNTH_FUNDING.get(raw) if isinstance(raw, str) else None
        return Listed(
            id=_identity(row, "id"),
            availability=_synth_availability(row),
            funding=stated or _known(FundingSource, raw) or funding,
            display_name=_text(row.get("display_name")),
            efforts=_efforts(_all_known(ReasoningEffort, row.get("supported_efforts")), row.get("default_effort")),
            inputs=_all_known(Modality, row.get("modalities")),
            context_tokens=_count(row.get("context_window")),
            price=_price(row.get("price_units")),
        )

    return _unique(read(row) for row in _rows(payload, "data") if row.get("hidden") is not True)


def eligibility_rows(models: list[str]) -> tuple[Listed, ...]:
    """The models Core allows a signed-in account that has not opened a session yet."""
    return _unique(
        Listed(id=identity, availability=AvailabilityReason.AVAILABLE, funding=FundingSource.SYNTH_FREE)
        for identity in models
    )


def chatgpt_rows(payload: object) -> tuple[Listed, ...]:
    """The account's ChatGPT list. The documentation promises `slug`, `display_name` and `visibility`."""
    def levels(row: Mapping[str, object]) -> tuple[ReasoningEffort, ...] | None:
        raw = row.get("supported_reasoning_levels")
        if raw is None:
            return None
        if not isinstance(raw, list) or not all(isinstance(level, Mapping) for level in raw):
            raise InvalidList("supported_reasoning_levels")
        return _all_known(ReasoningEffort, [level.get("effort") for level in raw])

    return _unique(
        Listed(
            id=_identity(row, "slug"),
            availability=AvailabilityReason.AVAILABLE,
            funding=FundingSource.CHATGPT_SUBSCRIPTION,
            display_name=_text(row.get("display_name")),
            efforts=_efforts(levels(row), row.get("default_reasoning_level")),
            inputs=_all_known(Modality, row.get("input_modalities")),
            context_tokens=_count(row.get("context_window")),
        )
        for row in _rows(payload, "models")
        if row.get("visibility") == _CHATGPT_LISTED
    )


def _first(row: Mapping[str, object], names: tuple[str, ...]) -> object:
    return next((row[name] for name in names if row.get(name) is not None), None)


def _reported(kind: type[_Known], raw: object) -> tuple[_Known, ...] | None:
    """The values of KIND in a field the shape does not promise. One that says nothing we know was not reported."""
    known = _all_known(kind, raw) if isinstance(raw, list) else None
    return known if known or raw == [] else None


def _modalities(row: Mapping[str, object], side: str) -> tuple[Modality, ...] | None:
    shape = row.get("architecture")
    nested = shape.get(side) if isinstance(shape, Mapping) else None
    return _reported(Modality, row.get(side) or nested) or None


def _converses(model: Listed, row: Mapping[str, object]) -> bool:
    """Whether a model this version does not know can run an agent, by its name and what its row says.

    Nothing marks the other kinds in this shape, so the words of their names do.
    """
    outputs = _modalities(row, "output_modalities")
    accepted = row.get("supported_parameters")
    said = {word for text in (model.id, row.get("type"), row.get("task")) if isinstance(text, str)
            for word in _WORD.split(text.lower())}
    return (
        not said & _OTHER_KINDS
        and model.id not in _FILE_EDITORS
        and (outputs is None or Modality.TEXT in outputs)
        and (model.inputs is None or Modality.TEXT in model.inputs)
        and (not isinstance(accepted, list) or "tools" in accepted)
        and (model.context_tokens is None or model.context_tokens >= 2 * LIMITS.step_output_tokens)
    )


def openai_rows(payload: object, known: Container[str]) -> tuple[Listed, ...]:
    """An OpenAI-style `/models` list: the KNOWN models and every other one that can run an agent.

    The shape promises only `id`. What else a row says is read under its usual names, and what it
    does not say stays unreported.
    """
    rows = _rows(payload, "data")
    if not rows:
        raise InvalidList("no models")
    taken: dict[str, Listed] = {}
    for row in rows:
        levels = _reported(ReasoningEffort, _first(row, ("supported_efforts", "supported_reasoning_efforts")))
        model = Listed(
            id=_identity(row, "id"),
            availability=AvailabilityReason.AVAILABLE,
            funding=FundingSource.BYOK,
            display_name=_text(_first(row, ("display_name", "name"))),
            efforts=_efforts(levels, _first(row, ("default_effort", "default_reasoning_effort"))),
            inputs=_modalities(row, "input_modalities"),
            context_tokens=_count(_first(row, ("context_length", "context_window", "max_model_len"))),
        )
        if model.id in known or _converses(model, row):
            taken.setdefault(model.id, model)
    return tuple(taken.values())
