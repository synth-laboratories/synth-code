"""The terminal's colours: what each kind of text means, on the background it is drawn on."""

from __future__ import annotations

import curses
import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class Ground(StrEnum):
    DARK = "dark"
    LIGHT = "light"
    # Nobody said: only colours the terminal itself chooses are safe.
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Ink:
    """One text style. `fg` and `bg` are xterm colour numbers; -1 is the terminal's own."""

    fg: int = -1
    bg: int = -1
    attr: int = 0


@dataclass(frozen=True, slots=True)
class _Tones:
    accent: int
    ok: int
    warn: int
    err: int
    muted: int
    code: int
    tint: Ink


# The nearest xterm colours to the house palette. Each reads at 4.5:1 or better on its ground.
_TONES = {
    Ground.DARK: _Tones(accent=79, ok=115, warn=222, err=210, muted=248, code=117, tint=Ink(252, 236)),
    Ground.LIGHT: _Tones(accent=23, ok=23, warn=94, err=124, muted=240, code=24, tint=Ink(238, 254)),
}
_CONTEXT = {
    Ground.DARK: {"context-purple": 141, "context-pink": 175, "context-teal": 73, "context-grey": 245},
    Ground.LIGHT: {"context-purple": 97, "context-pink": 125, "context-teal": 23, "context-grey": 240},
}
_BOLD = curses.A_BOLD
_DIM = curses.A_DIM


def ground(environ: Mapping[str, str], reported: Ground = Ground.UNKNOWN) -> Ground:
    """The background, from the owner's theme, then the terminal's own answer, then its variables."""
    theme = environ.get("SYNTH_CODE_THEME", "auto").casefold()
    if theme in (Ground.DARK, Ground.LIGHT):
        return Ground(theme)
    if reported is not Ground.UNKNOWN:
        return reported
    background = environ.get("COLORFGBG", "").split(";")[-1]
    return {"0": Ground.DARK, "8": Ground.DARK, "7": Ground.LIGHT, "15": Ground.LIGHT}.get(background, Ground.UNKNOWN)


def _plain(high_contrast: bool) -> dict[str, Ink]:
    """Weight alone: the styles with no colour, which every coloured set starts from."""
    faint = Ink() if high_contrast else Ink(attr=_DIM)
    return {
        **dict.fromkeys(("status", "core", "agent", "tool", "detail", "user", "code", "agent-notice",
                         "approval-card", "approval-actions"), Ink()),
        **dict.fromkeys(("approval", "error", "brand", "agent-warning", "approval-header", "approval-add",
                         "approval-del"), Ink(attr=_BOLD)),
        **dict.fromkeys(("selection", "needs-you"), Ink(attr=curses.A_REVERSE | _BOLD)),
        "muted": faint,
        "approval-meta": faint,
        **({"side": Ink(attr=_BOLD)} if high_contrast else {}),
    }


def _basic() -> dict[str, Ink]:
    """The terminal's own sixteen colours, which its owner already made readable."""
    return {
        "brand": Ink(curses.COLOR_CYAN, attr=_BOLD), "user": Ink(curses.COLOR_CYAN), "side": Ink(curses.COLOR_CYAN),
        "approval": Ink(curses.COLOR_YELLOW, attr=_BOLD), "error": Ink(curses.COLOR_RED, attr=_BOLD),
        "agent-warning": Ink(curses.COLOR_YELLOW, attr=_BOLD),
        "task-running": Ink(curses.COLOR_CYAN), "task-done": Ink(curses.COLOR_GREEN),
        "task-failed": Ink(curses.COLOR_RED),
        "approval-header": Ink(curses.COLOR_YELLOW, attr=_BOLD), "approval-actions": Ink(curses.COLOR_YELLOW),
        "approval-add": Ink(curses.COLOR_GREEN), "approval-del": Ink(curses.COLOR_RED),
    }


def _full(on: Ground) -> dict[str, Ink]:
    tone = _TONES[on]
    muted = Ink(tone.muted)
    return {
        "brand": Ink(tone.accent, attr=_BOLD), "user": Ink(tone.accent), "side": Ink(tone.accent),
        "approval": Ink(tone.warn, attr=_BOLD), "error": Ink(tone.err, attr=_BOLD),
        "agent-notice": Ink(tone.accent), "agent-warning": Ink(tone.warn, attr=_BOLD),
        "task-running": Ink(tone.accent), "task-done": Ink(tone.ok), "task-failed": Ink(tone.err),
        "approval-header": Ink(tone.warn, attr=_BOLD), "approval-actions": Ink(tone.warn),
        "approval-add": Ink(tone.ok), "approval-del": Ink(tone.err),
        "muted": muted, "approval-meta": muted, "code": Ink(tone.code),
        # The one filled mark on the screen.
        "needs-you": Ink(16 if on is Ground.DARK else 231, tone.warn, _BOLD),
    }


def inks(environ: Mapping[str, str], colours: int, reported: Ground = Ground.UNKNOWN) -> dict[str, Ink]:
    """Every text style for a terminal with COLOURS colours."""
    styles = _plain(environ.get("SYNTH_CODE_THEME", "").casefold() == "high-contrast")
    if "side" in styles or environ.get("NO_COLOR") or colours < 8:
        return styles
    on = ground(environ, reported)
    # COLORFGBG can come from an unrelated shell: enough to choose a text colour, not to paint a band.
    told = environ.get("SYNTH_CODE_THEME", "auto").casefold() == on or reported is on
    if colours < 256 or on is Ground.UNKNOWN:
        styles |= _basic()
        if not told or on is Ground.UNKNOWN:
            styles["user-turn"] = Ink() if on is Ground.UNKNOWN else styles["user"]
        if colours >= 256:
            styles |= {role: Ink(colour) for role, colour in _CONTEXT[Ground.LIGHT].items()}
        return styles
    styles |= _full(on) | {role: Ink(colour) for role, colour in _CONTEXT[on].items()}
    if on is Ground.LIGHT and environ.get("TERM_PROGRAM") == "rex":
        # Rex remaps indexed greys on a light surface: the owner's turn stands on Rex's own paper.
        styles["tool"] = styles["muted"]
        return styles
    tint = _TONES[on].tint if told else styles["user"]
    return styles | {"user-turn": tint, "image-label": Ink(_TONES[on].code, tint.bg)}


def palette(environ: Mapping[str, str] = os.environ, reported: Ground = Ground.UNKNOWN) -> dict[str, int]:
    """The curses attribute of each text style, with its colour pairs registered."""
    colours = curses.COLORS if not environ.get("NO_COLOR") and curses.has_colors() else 0
    chosen = inks(environ, colours, reported)
    if colours >= 8:
        curses.use_default_colors()
    pairs: dict[tuple[int, int], int] = {}
    styles = {}
    for role, ink in chosen.items():
        styles[role] = ink.attr
        if (key := (ink.fg, ink.bg)) == (-1, -1):
            continue
        if key not in pairs:
            pairs[key] = len(pairs) + 1
            curses.init_pair(pairs[key], *key)
        styles[role] |= curses.color_pair(pairs[key])
    if colours >= 256 and curses.COLOR_PAIRS >= 64:
        # A thumbnail is painted in 24 greys, whatever the background.
        for shade in range(24):
            curses.init_pair(40 + shade, -1, 232 + shade)
            styles[f"image-{shade}"] = curses.color_pair(40 + shade)
    return styles
