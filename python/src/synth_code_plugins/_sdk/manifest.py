"""Strict TOML loader. Entrypoints are names supplied by the fixture host."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable
from enum import StrEnum
from typing import TypeVar, cast

from .contracts import (
    MAX_PAYLOAD_BYTES,
    SYNTH_API,
    Activation,
    ApprovalTier,
    ContractError,
    CursorSpec,
    Density,
    EntrypointSpec,
    Manifest,
    ObserverSpec,
    PanelSpec,
    Permission,
    PrimitiveKind,
    Refusal,
    RefusalCode,
    SourceBounds,
    SourceProducer,
    SourceSpec,
    ToolSpec,
    ToolVerb,
    Transport,
    ViewSpec,
)

__all__ = ("load_manifest",)

_IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_PACK_MODULE = re.compile(r"synth_code_plugins\.([a-z][a-z0-9_]*)\.[a-z][a-z0-9_]*")
_OPTION = re.compile(r"[a-z-]{1,64}")
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_MAX_MANIFEST_CHARS = 64 * 1024
_MAX_DECLARATIONS = 64
T = TypeVar("T")
E = TypeVar("E", bound=StrEnum)


class _ManifestReader:
    def __init__(self) -> None:
        self.plugin = "<unknown>"

    def fail(self, field: str, detail: str) -> ContractError:
        return ContractError(Refusal(RefusalCode.MANIFEST_INVALID, self.plugin, field, detail))

    def table(
        self, value: object, field: str, required: str, optional: str = ""
    ) -> dict[str, object]:
        if not isinstance(value, dict):
            raise self.fail(field, "expected a TOML table")
        result = cast(dict[str, object], value)
        missing = set(required.split()) - result.keys()
        unknown = result.keys() - set((required + " " + optional).split())
        if missing or unknown:
            raise self.fail(
                field, f"missing fields {sorted(missing)}, unknown fields {sorted(unknown)}"
            )
        return result

    def identifier(self, value: object, field: str) -> str:
        if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
            raise self.fail(field, "expected a lowercase identifier (1–64 characters)")
        return value

    def integer(self, value: object, field: str, maximum: int) -> int:
        if type(value) is not int or not 1 <= value <= maximum:
            raise self.fail(field, f"expected an integer in 1..{maximum}")
        return value

    def choice(self, value: object, field: str, enum: type[E]) -> E:
        if not isinstance(value, str):
            raise self.fail(field, "expected a string enum")
        try:
            return enum(value)
        except ValueError as error:
            raise self.fail(field, f"unknown {enum.__name__} {value!r}") from error

    def items(self, value: object, field: str, parse: Callable[[object, str], T]) -> tuple[T, ...]:
        if not isinstance(value, list):
            raise self.fail(field, "expected an array")
        if len(value) > _MAX_DECLARATIONS:
            raise self.fail(field, f"array exceeds {_MAX_DECLARATIONS} entries")
        return tuple(parse(item, f"{field}[{index}]") for index, item in enumerate(value))

    def unique(self, values: tuple[T, ...], field: str) -> tuple[T, ...]:
        if len(values) != len(set(values)):
            raise self.fail(field, "duplicate entries")
        return values

    def identifiers(self, value: object, field: str) -> tuple[str, ...]:
        return self.unique(self.items(value, field, self.identifier), field)

    def source(self, value: object, field: str) -> SourceSpec:
        source = self.table(
            value, field, "id dialect dialect_version schema_ref transport bounds", "producer"
        )
        mode = self.choice(source["transport"], field + ".transport", Transport)
        required = "max_payload_bytes"
        if mode is Transport.OFFSET_APPEND:
            required += " max_tail_bytes"
        bounds = self.table(source["bounds"], field + ".bounds", required)
        max_tail_bytes = None
        if mode is Transport.OFFSET_APPEND:
            max_tail_bytes = self.integer(
                bounds["max_tail_bytes"], field + ".bounds.max_tail_bytes", MAX_PAYLOAD_BYTES
            )
        return SourceSpec(
            self.identifier(source["id"], field + ".id"),
            self.identifier(source["dialect"], field + ".dialect"),
            self.integer(source["dialect_version"], field + ".dialect_version", 2**31 - 1),
            self.identifier(source["schema_ref"], field + ".schema_ref"),
            mode,
            SourceBounds(
                self.integer(
                    bounds["max_payload_bytes"],
                    field + ".bounds.max_payload_bytes",
                    MAX_PAYLOAD_BYTES,
                ),
                max_tail_bytes,
            ),
            None
            if "producer" not in source
            else self.choice(source["producer"], field + ".producer", SourceProducer),
        )

    def panel(self, value: object, field: str) -> PanelSpec:
        panel = self.table(value, field, "id sources")
        sources = self.identifiers(panel["sources"], field + ".sources")
        if not sources:
            raise self.fail(field + ".sources", "panel must bind at least one source")
        return PanelSpec(self.identifier(panel["id"], field + ".id"), sources)

    def cursor(self, value: object, field: str) -> CursorSpec:
        cursor = self.table(value, field, "id schema_ref")
        return CursorSpec(
            self.identifier(cursor["id"], field + ".id"),
            self.identifier(cursor["schema_ref"], field + ".schema_ref"),
        )

    def view(self, value: object, field: str) -> ViewSpec:
        view = self.table(value, field, "id panel density primitive", "emits consumes")
        return ViewSpec(
            self.identifier(view["id"], field + ".id"),
            self.identifier(view["panel"], field + ".panel"),
            self.choice(view["density"], field + ".density", Density),
            self.choice(view["primitive"], field + ".primitive", PrimitiveKind),
            self.identifiers(view.get("emits", []), field + ".emits"),
            self.identifiers(view.get("consumes", []), field + ".consumes"),
        )

    def verb(self, value: object, field: str) -> ToolVerb:
        verb = self.table(value, field, "id approval input_schema_ref output_schema_ref")
        return ToolVerb(
            self.identifier(verb["id"], field + ".id"),
            self.choice(verb["approval"], field + ".approval", ApprovalTier),
            self.identifier(verb["input_schema_ref"], field + ".input_schema_ref"),
            self.identifier(verb["output_schema_ref"], field + ".output_schema_ref"),
        )


    def observer(self, value: object, field: str) -> ObserverSpec:
        row = self.table(value, field, "algorithm module options")
        module = row["module"]
        match = _PACK_MODULE.fullmatch(module) if isinstance(module, str) else None
        if match is None or match[1] != self.plugin.replace("-", "_"):
            raise self.fail(field + ".module", "expected a module of this pack")
        return ObserverSpec(
            self.identifier(row["algorithm"], field + ".algorithm"),
            match[0],
            self.items(row["options"], field + ".options", self.option),
        )

    def option(self, value: object, field: str) -> str:
        if not isinstance(value, str) or _OPTION.fullmatch(value) is None:
            raise self.fail(field, "expected a lowercase option word")
        return value


def load_manifest(toml: str) -> Manifest:
    """Parse a fixture plugin manifest, refusing unknown fields and closed-enum values."""
    reader = _ManifestReader()
    if len(toml) > _MAX_MANIFEST_CHARS:
        raise reader.fail("plugin.toml", f"manifest exceeds {_MAX_MANIFEST_CHARS} characters")
    try:
        document = tomllib.loads(toml)
    except tomllib.TOMLDecodeError as error:
        raise reader.fail("plugin.toml", str(error)) from error

    reader.plugin = reader.identifier(document.get("id"), "id")
    data = reader.table(
        document,
        "plugin.toml",
        "id version synth_api activation permissions entrypoints",
        "sources panels cursors views tool observers",
    )
    version = data["version"]
    if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
        raise reader.fail("version", "expected a numeric major.minor.patch version")
    synth_api = reader.integer(data["synth_api"], "synth_api", 2**31 - 1)
    if synth_api != SYNTH_API:
        raise ContractError(
            Refusal(
                RefusalCode.API_VERSION,
                reader.plugin,
                "synth_api",
                "unsupported SDK API",
                expected=SYNTH_API,
                actual=synth_api,
            )
        )
    entrypoints = reader.table(
        data["entrypoints"], "entrypoints", "", "skill context renderer tool"
    )

    tool = None
    if "tool" in data:
        tool_data = reader.table(data["tool"], "tool", "name verbs")
        verbs = reader.items(tool_data["verbs"], "tool.verbs", reader.verb)
        if not verbs:
            raise reader.fail("tool.verbs", "tool facade must declare at least one verb")
        reader.unique(tuple(verb.id for verb in verbs), "tool.verbs")
        tool = ToolSpec(reader.identifier(tool_data["name"], "tool.name"), verbs)

    manifest = Manifest(
        reader.plugin,
        version,
        synth_api,
        reader.choice(data["activation"], "activation", Activation),
        frozenset(
            reader.unique(
                reader.items(
                    data["permissions"],
                    "permissions",
                    lambda item, field: reader.choice(item, field, Permission),
                ),
                "permissions",
            )
        ),
        EntrypointSpec(
            **{
                key: reader.identifier(entrypoints[key], "entrypoints." + key)
                if key in entrypoints
                else None
                for key in ("skill", "context", "renderer", "tool")
            }
        ),
        reader.items(data.get("sources", []), "sources", reader.source),
        reader.items(data.get("panels", []), "panels", reader.panel),
        reader.items(data.get("cursors", []), "cursors", reader.cursor),
        reader.items(data.get("views", []), "views", reader.view),
        tool,
        reader.items(data.get("observers", []), "observers", reader.observer),
    )
    _validate_links(manifest)
    return manifest


def _validate_links(manifest: Manifest) -> None:
    reader = _ManifestReader()
    reader.plugin = manifest.id
    sources = set(reader.unique(tuple(source.id for source in manifest.sources), "sources"))
    panels = set(reader.unique(tuple(panel.id for panel in manifest.panels), "panels"))
    cursors = set(reader.unique(tuple(cursor.id for cursor in manifest.cursors), "cursors"))
    reader.unique(tuple(view.id for view in manifest.views), "views")
    reader.unique(tuple(row.algorithm for row in manifest.observers), "observers")
    for panel in manifest.panels:
        unknown_sources = set(panel.sources) - sources
        if unknown_sources:
            raise reader.fail(panel.id, f"undeclared sources {sorted(unknown_sources)}")
    for view in manifest.views:
        unknown_cursors = set(view.emits + view.consumes) - cursors
        if view.panel not in panels or unknown_cursors:
            raise reader.fail(
                view.id, f"unknown panel or cursors ({view.panel}, {sorted(unknown_cursors)})"
            )
    if bool(manifest.views) != (manifest.entrypoints.renderer is not None):
        raise reader.fail("entrypoints.renderer", "renderer and views must be declared together")
    if bool(manifest.tool) != (manifest.entrypoints.tool is not None):
        raise reader.fail(
            "entrypoints.tool", "tool entrypoint and facade must be declared together"
        )
    if manifest.views and Permission.UI_SLOTS not in manifest.permissions:
        raise reader.fail("permissions", "views require ui_slots")
    if (
        manifest.tool is not None
        and Permission.PAID_SPEND not in manifest.permissions
        and any(verb.approval is ApprovalTier.PAID_SPEND for verb in manifest.tool.verbs)
    ):
        raise reader.fail("permissions", "paid tool verbs require paid_spend")
