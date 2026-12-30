"""One way to print why a command did not run: words on a terminal, one JSON line for `--json` or a pipe."""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Final, NoReturn

from .labels import code_words, known_refusal
from .terminal_output import print_text

__all__ = ["CliInputError", "CommandParser", "print_error", "refusal_sentence"]


class CliInputError(Exception):
    """Typed refusal for invalid CLI boundary inputs (missing paths, bad flags, etc.)."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        hint: str | None = None,
        ids: dict[str, object] | None = None,
        exit_code: int = 2,
        plain: bool = False,
    ):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.hint = hint
        self.ids = ids
        self.exit_code = exit_code
        self.plain = plain

    def plain_text(self) -> str:
        """The refusal as plain sentences, without its internal code (SYN-6701)."""
        return self.detail + (" " + self.hint if self.hint else "")

    def payload(self) -> dict[str, object]:
        body: dict[str, object] = {
            "code": self.code,
            "service": "synth-code-cli",
            "stage": "cli",
            "detail": self.detail,
        }
        if self.hint:
            body["hint"] = self.hint
        if self.ids:
            body["ids"] = self.ids
        return body


# The next step of a refusal whose sender names none.
_NEXT: Final[Mapping[str, str]] = MappingProxyType({
    "alpha_sign_in_required": "synth-code login", "core_sign_in_required": "synth-code login",
})


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def refusal_sentence(error: Mapping[str, object]) -> str:
    """What is wrong, then the next step when the refusal has one. A code never stands in front of the words."""
    code = str(error.get("code") or "refused")
    detail, hint = error.get("detail"), error.get("hint")
    said = detail.strip() if isinstance(detail, str) else ""
    follow = hint if isinstance(hint, str) and hint else None
    step = _NEXT.get(code)
    if not said or said == code or said.startswith(code + ":"):
        rest = said.removeprefix(code).removeprefix(":").strip()
        plain = _sentence(known_refusal(code) or code_words(code))
        return follow or (f"{plain} · {rest}" if rest else plain) + ("" if step is None else f"\n  {step}")
    return _sentence(said) if follow is None else f"{_sentence(said)}\n  {follow}"


def _safe_fields(value: object) -> object:
    """Normalize JSON sequences and scrub keys before redacting named values."""
    from .redact import redact

    if isinstance(value, Mapping):
        return {redact(k)[0] if isinstance(k, str) else k: _safe_fields(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_fields(item) for item in value]
    return value


def print_error(error: Mapping[str, object], *, words: str | None = None, as_json: bool | None = None) -> None:
    """Print one refusal to standard error. Without AS_JSON the `--json` of the command line decides."""
    from .redact import redact, redact_value

    safe_error = redact_value(_safe_fields(error))
    wants_json = "--json" in sys.argv[1:] if as_json is None else as_json
    if wants_json or not sys.stderr.isatty():
        print(json.dumps({"error": safe_error}), file=sys.stderr)
    else:
        message = refusal_sentence(safe_error) if words is None else words
        print_text(redact(message)[0], file=sys.stderr)


_CHOICES_SHOWN = 5
# The opening of argparse's one message for everything a command lacks; names follow, divided by commas.
_REQUIRED = "the following arguments are required: "


def listed_choices(choices: Iterable[object]) -> str:
    names = [str(choice) for choice in choices]
    return ", ".join(names[:_CHOICES_SHOWN]) + (", …" if len(names) > _CHOICES_SHOWN else "")


def _name(action: argparse.Action) -> str:
    """What a person calls ACTION: its option, its shown name, else its name in words."""
    if action.option_strings:
        return action.option_strings[-1]
    if action.dest == "verb" or action.dest.endswith("_action"):
        return "command"
    return action.metavar if isinstance(action.metavar, str) else code_words(action.dest)


class CommandParser(argparse.ArgumentParser):
    """A mistyped command is one sentence on a terminal. A pipe keeps argparse's usage and message."""

    def _check_value(self, action: argparse.Action, value: object) -> None:
        if action.choices is None or value in action.choices or not sys.stderr.isatty():
            super()._check_value(action, value)
            return
        choices = [str(choice) for choice in action.choices]
        from difflib import get_close_matches

        near = get_close_matches(str(value), choices, n=1)
        what = "command" if isinstance(action, argparse._SubParsersAction) else _name(action)
        raise argparse.ArgumentError(None, f"unknown {what}: {value} · " + (f"{near[0]}?" if near else listed_choices(choices)))

    def _get_value(self, action: argparse.Action, arg_string: str) -> object:
        try:
            return super()._get_value(action, arg_string)
        except argparse.ArgumentError as error:
            said = error.__context__
            if not sys.stderr.isatty() or (isinstance(said, argparse.ArgumentTypeError) and action.option_strings):
                raise
            # The type's own words stay; argparse's `invalid int value` names a Python type.
            if isinstance(said, argparse.ArgumentTypeError):
                raise argparse.ArgumentError(None, str(said)) from error
            wanted = {int: "a whole number", float: "a number"}.get(action.type, "valid")
            raise argparse.ArgumentError(None, f"{_name(action)} is not {wanted}: {arg_string}") from error

    def _lacks(self, names: list[str]) -> str:
        """The first line for a command that lacks NAMES: the commands it has, or what to add."""
        absent = [action for action in self._actions
                  if {"/".join(action.option_strings), action.metavar, action.dest} & set(names)]
        for action in absent:
            if isinstance(action, argparse._SubParsersAction):
                return f"Command missing · {listed_choices(action.choices)}"
        return "Missing: " + ", ".join(map(_name, absent))

    def error(self, message: str) -> NoReturn:
        if not sys.stderr.isatty():
            super().error(message)
        said = self._lacks(message.removeprefix(_REQUIRED).split(", ")) if message.startswith(_REQUIRED) else message
        print_text(f"{_sentence(said)}\n  {self.prog} --help", file=sys.stderr)
        raise SystemExit(2)
