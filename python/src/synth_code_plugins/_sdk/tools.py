"""Lazy model tool catalog bound to engine-authorized sources."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from itertools import islice

from .contracts import MAX_CONTEXT_CHARS, ApprovalTier, JsonObject, ToolReceipt
from .discovery import bundled_entries
from .pack import Gateway, Pack
from .surfaces import display_line

_SOURCE_COUNT_MAX = 64

# Base inline packs always loaded directly in Edition.PUBLIC, plus release-scoped
# cloud packs whose tagged lines are stripped by export_public.py when dropped.
_PUBLIC_INLINE_PACKS: frozenset[str] = frozenset(
    {
        "jobs",
        "core",
        "dspy",
        "gepa-ai",
        "tracepress",
    }
)


def runs_in_process(name: str) -> bool:
    """Whether a bundled pack draws in the caller's process in every edition."""
    return name in _PUBLIC_INLINE_PACKS


class PackLoadError(RuntimeError):
    """A bundled pack entry point failed to import or declared a different pack id."""

    def __init__(self, entrypoint: str, target: str, cause: str) -> None:
        self.entrypoint = entrypoint
        self.target = target
        self.cause = cause
        super().__init__(f"pack_load_failed: {entrypoint} ({target}): {cause}")


def packs(
    *,
    failed: list[PackLoadError] | None = None,
    include: Collection[str] | None = None,
) -> dict[str, Pack]:
    """Load bundled packs; any load failure raises ``PackLoadError``.

    Pass ``failed`` only where one broken pack must not take down its siblings
    (the surface host's poison isolation): failures are then recorded there as
    typed errors instead of raised. Discovery refusals always raise.
    """
    available = {}
    if include is not None and not include:
        return available
    for entry in bundled_entries("synth_code.bundled_packs"):
        if include is not None and entry.name not in include:
            continue
        try:
            from synth_code.edition import BUILD_EDITION, Edition

            isolated_econ = entry.name == "econ"
            if isolated_econ or (
                BUILD_EDITION is Edition.PUBLIC
                and entry.name not in _PUBLIC_INLINE_PACKS
            ):
                from .backend_environment import PUBLIC_PACKS
                from .backend_process import BackendRefused
                from .public_adapter import load_public

                if entry.name not in PUBLIC_PACKS:
                    continue
                try:
                    pack = load_public(entry.name)
                except BackendRefused as error:
                    raise PackLoadError(entry.name, entry.value, error.code) from error
                if pack is None:
                    continue
            else:
                if BUILD_EDITION is Edition.PUBLIC and entry.value != f"synth_code_plugins.{entry.name.replace('-', '_')}:PACK":
                    raise PackLoadError(entry.name, entry.value, "unexpected bundled target")
                pack = _load(entry)
        except PackLoadError as error:
            if failed is None:
                raise
            failed.append(error)
            continue
        available[entry.name] = pack
    from synth_code import downloaded_packs
    from synth_code.extension_downloads import DownloadRefused

    for name in downloaded_packs.installed():
        if include is not None and name not in include:
            continue
        try:
            available[name] = downloaded_packs.load(name)
        except DownloadRefused as error:
            refusal = PackLoadError(name, "downloaded", error.code)
            if failed is None:
                raise refusal from error
            failed.append(refusal)
    return available


def _load(entry) -> Pack:
    try:
        pack = entry.load()
    except Exception as error:
        # Re-raised typed with the entrypoint named.
        raise PackLoadError(
            entry.name, entry.value, f"{type(error).__name__}: {error}"
        ) from error
    declared = getattr(getattr(pack, "manifest", None), "id", None)
    if declared != entry.name:
        raise PackLoadError(
            entry.name, entry.value, f"manifest id {declared!r} does not match the entrypoint"
        )
    return pack


def _scope(
    active_sources: Sequence[Mapping[str, object]],
) -> dict[tuple[str, str], list[str]]:
    scope: dict[tuple[str, str], list[str]] = {}
    for entry in islice(active_sources, _SOURCE_COUNT_MAX):
        source, plugin, name = (
            entry.get("source"),
            entry.get("plugin"),
            entry.get("name"),
        )
        if (
            isinstance(source, str)
            and 0 < len(source) <= 128
            and isinstance(plugin, str)
            and isinstance(name, str)
        ):
            identities = scope.setdefault((plugin, name), [])
            if source not in identities:
                identities.append(source)
    return scope


def definitions(active_sources: Sequence[Mapping[str, object]]) -> list[JsonObject]:
    """Advertise only read tools for packs with a registered, granted source."""
    scope = _scope(active_sources)
    definitions = []
    for plugin, pack in packs(include={plugin for plugin, _ in scope}).items():
        tool = pack.manifest.tool
        if tool is None or not scope.get((plugin, tool.name)):
            continue
        read_verbs = [
            verb.id for verb in tool.verbs if verb.approval is ApprovalTier.READ
        ]
        if not read_verbs:
            continue
        definitions.append(
            {
                "name": tool.name,
                "description": f"Read registered {plugin} source state.",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["op", "source"],
                    "properties": {
                        "op": {"type": "string", "enum": read_verbs},
                        "source": {"type": "string", "enum": scope[plugin, tool.name]},
                    },
                },
            }
        )
    return definitions


def turn_context(active_sources: Sequence[Mapping[str, object]]) -> str:
    """Supply bounded skills only for exact tool grants in the current turn."""
    scope = _scope(active_sources)
    hints = []
    remaining = MAX_CONTEXT_CHARS
    for plugin, pack in packs(include={plugin for plugin, _ in scope}).items():
        tool = pack.manifest.tool
        if tool is None or pack.manifest.entrypoints.skill is None:
            continue
        sources = scope.get((plugin, tool.name), ())
        if not sources:
            continue
        _, delimiter, body = pack.skill[3:].partition("---")
        skill = body if pack.skill.startswith("---") and delimiter else pack.skill
        heading = display_line(f"{tool.name} · {', '.join(sources[:2])}")
        instructions = display_line(" ".join(skill.split()))
        hint = f"{heading}. {instructions}".rstrip()
        if remaining <= len(heading):
            break
        hints.append(hint[:remaining])
        remaining -= len(hints[-1]) + 1
    return "\n".join(hints)


def invoke(
    gateway: Gateway,
    active_sources: Sequence[Mapping[str, object]],
    name: str,
    arguments: JsonObject,
) -> ToolReceipt:
    """Honor only the per-turn grant and the facade's declared read posture."""
    scope = _scope(active_sources)
    if arguments.keys() != {"op", "source"}:
        raise ValueError("Pack tool requires a declared operation and source")
    operation, source = arguments["op"], arguments["source"]
    if not isinstance(operation, str) or not isinstance(source, str):
        raise TypeError("Pack tool operation and source must be text")
    for plugin, pack in packs(include={plugin for plugin, _ in scope}).items():
        tool = pack.manifest.tool
        if tool is None or tool.name != name:
            continue
        if source not in scope.get((plugin, name), ()):
            raise ValueError(f"Source {source} is outside the current tool grant")
        if not any(
            verb.id == operation and verb.approval is ApprovalTier.READ
            for verb in tool.verbs
        ):
            raise ValueError(f"Operation {operation} is outside the current tool grant")
        return pack.manage(gateway, operation, source)
    raise ValueError("Unknown pack tool")
