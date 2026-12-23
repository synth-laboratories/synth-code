"""Typed parameter widget specifications and fail-closed validation."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import notebook_project as nb_project
from . import notebook_review as review
from .limits import LIMITS

__all__ = (
    "DeclaredSeed",
    "ParameterWidget",
    "SeedState",
    "WidgetError",
    "WidgetKind",
    "declared_seed",
    "load_widget_specs",
    "parse_parameter_widgets",
    "validate_widget_overrides",
)

_MAX_WIDGET_BYTES = LIMITS.notebook_experiment_widgets_max_widget_bytes
_MAX_ENUM_OPTIONS = LIMITS.notebook_experiment_widgets_max_enum_options
_MAX_STR_LEN = LIMITS.notebook_experiment_widgets_max_str_len
_SEED_MAX = 4_294_967_295
_SEED_DEFAULT_MAX = 2_147_483_647
_WIDGET_KEYS = frozenset({"kind", "min", "max", "step", "options", "label"})


class WidgetError(ValueError):
    """Fail-closed refusal for invalid parameter widget definitions or values."""

    code = "invalid_parameter_widget"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")


class WidgetKind(StrEnum):
    SLIDER = "slider"
    SEED = "seed"
    ENUM = "enum"
    BOOL = "bool"
    NUMBER = "number"
    TEXT = "text"


class SeedState(StrEnum):
    DECLARED = "declared"
    NOT_DECLARED = "not_declared"


@dataclass(frozen=True, slots=True)
class DeclaredSeed:
    """Seeds a run's parameters name. A cell may still draw from others we cannot see."""

    values: Mapping[str, Any]

    @property
    def state(self) -> SeedState:
        return SeedState.DECLARED if self.values else SeedState.NOT_DECLARED

    def to_dict(self) -> dict[str, Any]:
        return {"state": str(self.state), "values": dict(self.values)}


def _is_seed_key(key: str) -> bool:
    return key == "seed" or key.endswith("_seed")


def _names_seed(key: str, value: Any) -> bool:
    # A plural key names seeds only when it lists them: "n_seeds" is a count.
    listed = isinstance(value, list) and bool(value) and (key == "seeds" or key.endswith("_seeds"))
    return listed or (_is_seed_key(key) and value is not None)


def declared_seed(parameters: Mapping[str, Any] | None) -> DeclaredSeed:
    """Copy the seeds declared in a run's parameters; never infer one from the code."""
    declared = parameters or {}
    return DeclaredSeed({key: declared[key] for key in sorted(declared) if _names_seed(key, declared[key])})


def _is_finite_number(value: Any) -> bool:
    return type(value) in {int, float} and math.isfinite(value) and -1e12 <= value <= 1e12


def _scalar_type(value: Any) -> str:
    if type(value) is bool:
        return "bool"
    if type(value) is int and -1e12 <= value <= 1e12:
        return "int"
    if type(value) is float and _is_finite_number(value):
        return "float"
    if type(value) is str and len(value) <= _MAX_STR_LEN and "\x00" not in value:
        return "str"
    raise WidgetError("parameter value must be bounded scalar")


def _same_family(left: str, right: str) -> bool:
    return (left in {"int", "float"} and right in {"int", "float"}) or left == right


def _option_matches(value: Any, option: Any) -> bool:
    if type(value) is bool or type(option) is bool:
        return type(value) is type(option) and value is option
    if type(value) is str or type(option) is str:
        return type(value) is type(option) and value == option
    if type(value) in {int, float} and type(option) in {int, float}:
        return value == option
    return False


@dataclass(frozen=True, slots=True)
class ParameterWidget:
    key: str
    kind: WidgetKind
    value: bool | int | float | str
    value_type: str
    min_value: int | float | None = None
    max_value: int | float | None = None
    step: int | float | None = None
    options: tuple[bool | int | float | str, ...] = ()
    label: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip() or len(self.key) > 128:
            raise WidgetError("invalid widget key")
        if not isinstance(self.kind, WidgetKind):
            raise WidgetError(f"unknown widget kind for {self.key}")
        if _scalar_type(self.value) != self.value_type:
            raise WidgetError(f"value type mismatch for {self.key}")
        if not isinstance(self.label, str) or len(self.label) > 128 or "\x00" in self.label:
            raise WidgetError(f"invalid widget label for {self.key}")
        self._validate_kind()

    def _validate_kind(self) -> None:
        if self.kind == WidgetKind.SLIDER:
            if self.value_type not in {"int", "float"}:
                raise WidgetError(f"slider requires numeric value: {self.key}")
            if not (
                _is_finite_number(self.min_value)
                and _is_finite_number(self.max_value)
                and _is_finite_number(self.step)
            ):
                raise WidgetError(f"slider requires min, max and step: {self.key}")
            assert self.min_value is not None and self.max_value is not None and self.step is not None
            if self.min_value >= self.max_value or self.step <= 0:
                raise WidgetError(f"invalid slider bounds for {self.key}")
            if not (self.min_value <= self.value <= self.max_value):  # type: ignore[operator]
                raise WidgetError(f"value outside slider range: {self.key}")
            if self.options:
                raise WidgetError(f"slider cannot declare options: {self.key}")
            return
        if self.kind == WidgetKind.SEED:
            if type(self.value) is not int:
                raise WidgetError(f"seed requires integer value: {self.key}")
            lo = 0 if self.min_value is None else self.min_value
            hi = _SEED_DEFAULT_MAX if self.max_value is None else self.max_value
            step = 1 if self.step is None else self.step
            if type(lo) is not int or type(hi) is not int or type(step) is not int:
                raise WidgetError(f"seed bounds must be integers: {self.key}")
            if lo < 0 or hi > _SEED_MAX or lo >= hi or step != 1:
                raise WidgetError(f"invalid seed bounds for {self.key}")
            if not (lo <= self.value <= hi):
                raise WidgetError(f"seed out of bounds for {self.key}")
            return
        if self.kind == WidgetKind.ENUM:
            if not isinstance(self.options, tuple) or not 2 <= len(self.options) <= _MAX_ENUM_OPTIONS:
                raise WidgetError(f"enum requires 2..{_MAX_ENUM_OPTIONS} options: {self.key}")
            seen: list[Any] = []
            for opt in self.options:
                if not _same_family(_scalar_type(opt), self.value_type):
                    raise WidgetError(f"enum option type mismatch: {self.key}")
                if any(_option_matches(opt, prior) for prior in seen):
                    raise WidgetError(f"duplicate enum option: {self.key}")
                seen.append(opt)
            if not any(_option_matches(self.value, opt) for opt in self.options):
                raise WidgetError(f"value not in enum options: {self.key}")
            return
        if self.kind == WidgetKind.BOOL:
            if type(self.value) is not bool:
                raise WidgetError(f"bool widget requires boolean: {self.key}")
            return
        if self.kind == WidgetKind.NUMBER:
            if self.value_type not in {"int", "float"}:
                raise WidgetError(f"number widget requires numeric value: {self.key}")
            if self.min_value is not None and not _is_finite_number(self.min_value):
                raise WidgetError(f"invalid min for {self.key}")
            if self.max_value is not None and not _is_finite_number(self.max_value):
                raise WidgetError(f"invalid max for {self.key}")
            if self.step is not None and (not _is_finite_number(self.step) or self.step <= 0):
                raise WidgetError(f"invalid step for {self.key}")
            if self.min_value is not None and self.max_value is not None and self.min_value >= self.max_value:
                raise WidgetError(f"min must be less than max: {self.key}")
            if self.min_value is not None and self.value < self.min_value:  # type: ignore[operator]
                raise WidgetError(f"value below min for {self.key}")
            if self.max_value is not None and self.value > self.max_value:  # type: ignore[operator]
                raise WidgetError(f"value above max for {self.key}")
            return
        if self.kind == WidgetKind.TEXT and type(self.value) is not str:
            raise WidgetError(f"text widget requires string: {self.key}")

    def validate_candidate(self, candidate: Any) -> None:
        vtype = _scalar_type(candidate)
        if not _same_family(self.value_type, vtype):
            raise WidgetError(f"widget type mismatch for {self.key}")
        ParameterWidget(
            key=self.key,
            kind=self.kind,
            value=candidate,
            value_type=vtype,
            min_value=self.min_value,
            max_value=self.max_value,
            step=self.step,
            options=self.options,
            label=self.label,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "key": self.key,
            "kind": str(self.kind),
            "type": self.value_type,
            "value": self.value,
        }
        if self.label:
            payload["label"] = self.label
        if self.min_value is not None:
            payload["min"] = self.min_value
        if self.max_value is not None:
            payload["max"] = self.max_value
        if self.step is not None:
            payload["step"] = self.step
        if self.options:
            payload["options"] = list(self.options)
        return payload


def parse_parameter_widgets(
    parameters: Mapping[str, Any], widget_specs: Mapping[str, Any] | None = None
) -> tuple[ParameterWidget, ...]:
    """Validate explicit widget specs against scalar parameters and infer safe defaults."""
    if not isinstance(parameters, Mapping):
        raise WidgetError("parameters must be a mapping")
    specs: Mapping[str, Any] = {} if widget_specs is None else widget_specs
    if not isinstance(specs, Mapping):
        raise WidgetError("widget_specs must be a mapping")
    for spec_key in specs:
        if spec_key not in parameters:
            raise WidgetError(f"unknown widget key: {spec_key}")
    widgets: list[ParameterWidget] = []
    for key in sorted(parameters):
        val = parameters[key]
        vtype = _scalar_type(val)
        raw_spec = specs.get(key)
        if raw_spec is not None:
            if not isinstance(raw_spec, Mapping):
                raise WidgetError(f"widget spec must be object: {key}")
            unknown = set(raw_spec) - _WIDGET_KEYS
            if unknown:
                raise WidgetError(f"unknown widget fields for {key}: {', '.join(sorted(unknown))}")
            raw_kind = raw_spec.get("kind")
            try:
                kind = WidgetKind(raw_kind)
            except ValueError as exc:
                raise WidgetError(f"unknown widget kind: {raw_kind}") from exc
            opts = raw_spec.get("options")
            if opts is not None and not isinstance(opts, (list, tuple)):
                raise WidgetError(f"options must be a list: {key}")
            min_v, max_v, step_v = raw_spec.get("min"), raw_spec.get("max"), raw_spec.get("step")
            if kind == WidgetKind.SEED:
                min_v = 0 if min_v is None else min_v
                max_v = _SEED_DEFAULT_MAX if max_v is None else max_v
                step_v = 1 if step_v is None else step_v
            widgets.append(
                ParameterWidget(
                    key=key,
                    kind=kind,
                    value=val,
                    value_type=vtype,
                    min_value=min_v,
                    max_value=max_v,
                    step=step_v,
                    options=tuple(opts) if opts is not None else (),
                    label=raw_spec.get("label", ""),
                )
            )
            continue
        if vtype == "bool":
            widgets.append(ParameterWidget(key=key, kind=WidgetKind.BOOL, value=val, value_type=vtype))
        elif (
            vtype == "int"
            and _is_seed_key(key)
            and 0 <= val <= _SEED_DEFAULT_MAX
        ):
            widgets.append(
                ParameterWidget(
                    key=key,
                    kind=WidgetKind.SEED,
                    value=val,
                    value_type=vtype,
                    min_value=0,
                    max_value=_SEED_DEFAULT_MAX,
                    step=1,
                )
            )
        elif vtype in {"int", "float"}:
            widgets.append(ParameterWidget(key=key, kind=WidgetKind.NUMBER, value=val, value_type=vtype))
        else:
            widgets.append(ParameterWidget(key=key, kind=WidgetKind.TEXT, value=val, value_type=vtype))
    return tuple(widgets)


def validate_widget_overrides(
    widgets: Sequence[ParameterWidget], overrides: Mapping[str, Any]
) -> None:
    by_key = {w.key: w for w in widgets}
    for key, value in overrides.items():
        if key not in by_key:
            raise WidgetError(f"unknown parameter key: {key}")
        by_key[key].validate_candidate(value)


def load_widget_specs(project_root: Path, parameters_path: str) -> dict[str, Any] | None:
    """Passively load sibling <stem>.widgets.json if present; fail closed if invalid/symlinked."""
    parts = tuple(parameters_path.split("/"))
    if any(not p or p.startswith(".") for p in parts) or not parts[-1].lower().endswith(".json"):
        raise WidgetError("invalid parameters_path for widgets")
    widget_name = f"{parts[-1][:-5]}.widgets.json"
    try:
        with review._directory(project_root, parts[:-1]) as directory:
            try:
                raw, _ = review._read(directory, widget_name, maximum=_MAX_WIDGET_BYTES)
            except review.ReviewError as exc:
                if exc.code == review.ReviewErrorCode.MISSING:
                    return None
                raise WidgetError(f"widget spec unavailable: {exc}") from exc
    except (review.ReviewError, OSError) as exc:
        raise WidgetError(f"widget spec unavailable: {exc}") from exc
    try:
        data = nb_project._loads_strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, nb_project.ProjectError, ValueError, RecursionError) as exc:
        raise WidgetError("widget spec must be valid JSON") from exc
    if not isinstance(data, dict):
        raise WidgetError("widget spec must be a JSON object")
    return data
