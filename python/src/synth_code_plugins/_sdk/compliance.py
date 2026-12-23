"""Reusable probes for fixture-plugin rendering and fault isolation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .contracts import Health, Refusal, RefusalCode
from .registry import FixturePlugin
from .surfaces import RenderedView

__all__ = ("RenderWitness", "check_isolation", "check_render")


@dataclass(frozen=True, slots=True)
class RenderWitness:
    view: str
    lines: tuple[str, ...]
    health: tuple[tuple[str, Health], ...]


def check_render(plugin: FixturePlugin, witness: RenderWitness) -> None:
    """Compare a rendered fixture against an exact transcript and health witness."""
    output = plugin.await_render(witness.view)
    expected = RenderedView(witness.lines, witness.health)
    if output != expected:
        raise AssertionError(
            f"{plugin.manifest.id}/{witness.view}: expected {expected!r}, got {output!r}"
        )
    if any(not line.isprintable() for line in witness.lines if line):
        raise AssertionError(
            f"{plugin.manifest.id}/{witness.view}: witness contains terminal controls"
        )


def check_isolation(
    poison: Callable[[], object],
    unaffected: Callable[[], object],
    *,
    expected_refusal: RefusalCode = RefusalCode.CALLBACK_FAILED,
) -> None:
    """Prove a named refusal and that a separate surface retains its known-good result."""
    before = unaffected()
    if isinstance(before, Refusal):
        raise AssertionError(f"baseline surface already refused: {before!r}")  # noqa: TRY004
    refusal = poison()
    if not isinstance(refusal, Refusal) or refusal.code is not expected_refusal:
        raise AssertionError(f"expected {expected_refusal.value}, got {refusal!r}")
    after = unaffected()
    if after != before:
        raise AssertionError(f"poison affected a sibling surface: {before!r} -> {after!r}")
