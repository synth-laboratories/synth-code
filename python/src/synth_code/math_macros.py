"""Macros that a text defines for its own formulas: read as literal definitions, expanded as text.

`expand` puts a macro's meaning in the place of its name and says nothing else: a formula whose macro has two
meanings, lacks an argument or grows without end is refused whole, so its LaTeX stays. `math.js` follows the same
rules in the app; `tests/fixtures/math_macros.json` holds both to them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from string import ascii_letters

from .limits import LIMITS
from .math_builtins import BUILT_IN

__all__ = [
    "NO_MACROS", "Definition", "Expansion", "Fault", "Macro", "Owner", "Scope", "definition_line", "definitions", "expand",
    "manuscript_scope", "may_define", "opens_definition",
]


class Fault(Enum):
    """Why the macros of a formula are not put in."""

    TWO_MEANINGS = "two meanings"
    UNUSABLE = "unsupported definition"
    NO_ARGUMENT = "missing argument"
    TOO_LONG = "too many expansions"


class Owner(Enum):
    """Whose definition it is. What the person and the manuscript define holds for every agent."""

    SHARED = "shared"
    AGENT = "agent"


@dataclass(frozen=True, slots=True)
class Macro:
    arity: int
    default: str | None
    body: str


@dataclass(frozen=True, slots=True)
class Definition:
    """One definition in a text. MACRO is None when its name is known and its meaning cannot be used."""

    name: str
    macro: Macro | None
    start: int
    end: int
    # `\\providecommand` leaves a name that has a meaning alone.
    provides: bool = False


_HEADS = frozenset(f"\\{name}" for name in (
    "newcommand", "renewcommand", "providecommand", "DeclareRobustCommand", "DeclareMathOperator", "def"))
# These change meanings in ways that a literal definition does not say.
_FORBIDDEN = frozenset(f"\\{name}" for name in ("let", "futurelet", "gdef", "edef", "xdef", "global", "long", "newenvironment"))
_DEFINING = _HEADS | _FORBIDDEN
_CONTROL = re.compile(r"\\(?:[A-Za-z@]+|.)", re.DOTALL)
_TOKEN = re.compile(r"\\(?:[A-Za-z@]+|.)|\s+|.", re.DOTALL)
_NAME = re.compile(r"\*?\s*(?:\{\s*(\\(?:[A-Za-z@]+|[^A-Za-z@\s]))\s*\}|(\\(?:[A-Za-z@]+|[^A-Za-z@\s])))\s*")
_ARITY = re.compile(r"\[([0-9])\]\s*")
_PARAMETERS = re.compile(r"(?:#[1-9]\s*)*")
_BRACKETS = re.compile(r"\\.|[{}\]]", re.DOTALL)
_COMMENT = re.compile(r"(?<!\\)%[^\n]*")
_LINE_START = re.compile(r" {0,3}(?=\\)")
_LINE_END = re.compile(r"[ \t]*(?:\n|\Z)")
_BLANKS = re.compile(r"[ \t]*")
_GAP = re.compile(r"\s*")
_EMPTY_LINE = re.compile(r"\n[ \t]*\n")

# How many arguments a built-in command takes: a macro in the place of one is one argument, whatever it holds.
_ARGUMENTS = {f"\\{name}": count for count, names in {
    1: """text textrm textbf textit texttt textsf textnormal textup textmd mbox hbox mathrm mathit mathnormal mathbb
        mathcal mathscr mathfrak mathbf boldsymbol bm pmb mathsf mathtt hat widehat bar overline tilde widetilde vec
        overrightarrow overleftarrow overleftrightarrow dot ddot dddot ddddot check widecheck breve acute grave mathring
        underline sqrt xrightarrow xleftarrow xRightarrow xLeftarrow underbrace overbrace boxed fbox tag pmod mod pod
        substack operatorname phantom hphantom vphantom mathop mathbin mathrel mathord mathopen mathclose mathpunct
        mathinner cancel bcancel xcancel smash llap rlap mathllap mathrlap mathclap""",
    2: "frac dfrac tfrac cfrac binom dbinom tbinom overset stackrel underset textcolor",
}.items() for name in names.split()}
_LETTERS = frozenset(ascii_letters + "@")
_STARRED = frozenset({"\\operatorname", "\\tag"})
_OPTIONAL = frozenset({"\\sqrt", "\\xrightarrow", "\\xleftarrow", "\\xRightarrow", "\\xLeftarrow", "\\smash", "\\cfrac"})


def may_define(text: str) -> bool:
    """Whether TEXT is worth a search for definitions."""
    return "\\" in text and any(head in text for head in ("\\newcommand", "\\renewcommand", "\\providecommand", "\\def", "\\Declare"))


def _closed(source: str, at: int, closing: str) -> int | None:
    """Where the group that opens at AT closes, or None within the longest body."""
    depth = 0
    for match in _BRACKETS.finditer(source, at + 1, at + LIMITS.macro_body_chars_max + 2):
        if match[0] == closing and depth == 0:
            return match.start()
        depth += (match[0] == "{") - (match[0] == "}")
        if depth < 0:
            return None
    return None


def _usable(body: str, arity: int) -> bool:
    """A body that says its meaning by itself: its own arguments, no comment and no further definition."""
    tokens = _TOKEN.findall(body)
    after = [*tokens[1:], ""]
    return "%" not in tokens and _DEFINING.isdisjoint(tokens) and all(
        following in "123456789"[:arity] and following for token, following in zip(tokens, after, strict=True) if token == "#")


def _definition(source: str, start: int) -> Definition | None:
    """The definition whose command stands at START; None when it names nothing."""
    head = _CONTROL.match(source, start)
    if head is None or head[0] not in _HEADS:
        return None
    named = _NAME.match(source, head.end())
    if named is None:
        return None
    name, at, arity, default = named[1] or named[2], named.end(), 0, None
    unusable = Definition(name, None, start, at)
    if head[0] == "\\def":
        parameters = _PARAMETERS.match(source, at)
        numbers = re.findall(r"[1-9]", parameters[0]) if parameters else []
        if numbers != list("123456789"[:len(numbers)]):
            return unusable
        arity, at = len(numbers), parameters.end() if parameters else at
    elif head[0] != "\\DeclareMathOperator" and (count := _ARITY.match(source, at)):
        arity, at = int(count[1]), count.end()
        if arity and source.startswith("[", at):
            if (closing := _closed(source, at, "]")) is None:
                return unusable
            default, at = source[at + 1:closing], closing + 1
            at = _GAP.match(source, at).end()
    if not source.startswith("{", at) or (closing := _closed(source, at, "}")) is None:
        return unusable
    body, end = source[at + 1:closing], closing + 1
    if not _usable(body, arity) or (default is not None and not _usable(default, 0)):
        return Definition(name, None, start, end)
    if head[0] == "\\DeclareMathOperator":
        star = "*" if source.startswith("*", head.end()) else ""
        body = f"\\operatorname{star}{{{body}}}"
    return Definition(name, Macro(arity, default, body), start, end, provides=head[0] == "\\providecommand")


def definitions(source: str) -> tuple[Definition, ...]:
    """Every definition in SOURCE, wherever it stands."""
    return tuple(_definitions(source))


def _definitions(source: str) -> Iterator[Definition]:
    at = 0
    while (match := _CONTROL.search(source, at)) is not None:
        found = _definition(source, match.start()) if match[0] in _HEADS else None
        if found is not None:
            yield found
        at = found.end if found is not None else match.end()


def definition_line(text: str, at: int) -> tuple[tuple[Definition, ...], int] | None:
    """The definitions of a line at AT that holds nothing else, and where it ends. A body may go on over lines."""
    start = _LINE_START.match(text, at)
    if start is None:
        return None
    found: list[Definition] = []
    at = start.end()
    while (one := _definition(text, at)) is not None:
        if _EMPTY_LINE.search(text, one.start, one.end):
            return None
        found.append(one)
        if one.macro is None and _LINE_END.match(text, one.end) is None:
            # What it meant is unknown, so the rest of its line belongs to it.
            stop = text.find("\n", one.end)
            return tuple(found), len(text) if stop < 0 else stop + 1
        at = _BLANKS.match(text, one.end).end()
    end = _LINE_END.match(text, at)
    return (tuple(found), end.end()) if found and end is not None else None


def opens_definition(text: str, at: int) -> bool:
    """Whether the end of TEXT from the line at AT may yet become a definition."""
    start = _LINE_START.match(text, at)
    if start is None or len(text) - at > 2 * LIMITS.macro_body_chars_max or _EMPTY_LINE.search(text, at):
        return False
    rest = text[start.end():]
    if any(head.startswith(rest) for head in _HEADS):
        return True
    line = definition_line(text, at)
    # A whole definition may be followed by another one on its line; an unusable one may still be arriving.
    return line is not None and (line[1] >= len(text) and not text.endswith("\n") or line[0][-1].macro is None) or (
        line is None and _CONTROL.match(rest) is not None and _CONTROL.match(rest)[0] in _HEADS and "\n" not in rest)


@dataclass(frozen=True, slots=True)
class Scope:
    """The macros that hold at one place of a conversation. A value of None is a name without a usable meaning."""

    shared: Mapping[str, Macro | None] = field(default_factory=dict)
    own: Mapping[str, Macro | None] = field(default_factory=dict)

    def __hash__(self) -> int:
        return hash((frozenset(self.shared.items()), frozenset(self.own.items())))

    def __bool__(self) -> bool:
        return bool(self.shared or self.own)

    def __contains__(self, name: str) -> bool:
        return name in self.own or name in self.shared

    def meaning(self, name: str) -> Macro | Fault:
        """The one meaning of a NAME in this scope, or why it has none.

        An agent's definition never changes what a command, the person or the manuscript already says.
        """
        if name not in self.own:
            return self.shared[name] or Fault.UNUSABLE
        own = self.own[name]
        if name in self.shared and own == self.shared[name]:
            return own or Fault.UNUSABLE
        if name in self.shared or name in BUILT_IN:
            return Fault.TWO_MEANINGS
        return own or Fault.UNUSABLE

    def with_definition(self, one: Definition, owner: Owner) -> Scope:
        if one.provides and (one.name in self or one.name in BUILT_IN):
            return self
        table = self.shared if owner is Owner.SHARED else self.own
        if table.get(one.name, Fault) == one.macro or (one.name not in table and len(table) >= LIMITS.macros_max):
            return self
        table = {**table, one.name: one.macro}
        return Scope(table, self.own) if owner is Owner.SHARED else Scope(self.shared, table)

    def with_all(self, definitions: Iterable[Definition], owner: Owner) -> Scope:
        scope = self
        for one in definitions:
            scope = scope.with_definition(one, owner)
        return scope

    def for_text(self, text: str) -> Scope:
        """Only what TEXT can use, so a new macro is no news to a text without it."""
        if not self or "\\" not in text:
            return NO_MACROS
        used: set[str] = set()
        names = {name for name in _CONTROL.findall(text) if name in self}
        while names:
            used |= names
            bodies = [f"{macro.default or ''} {macro.body}" for name in names
                      for macro in (self.own.get(name), self.shared.get(name)) if macro is not None]
            names = {name for body in bodies for name in _CONTROL.findall(body) if name in self} - used
        if not used:
            return NO_MACROS
        return Scope({name: self.shared[name] for name in self.shared if name in used},
                     {name: self.own[name] for name in self.own if name in used})


NO_MACROS = Scope()


@dataclass(frozen=True, slots=True)
class Expansion:
    """A formula with its macros put in, or why they are not, and what it defines itself."""

    tex: str
    definitions: tuple[Definition, ...] = ()
    fault: Fault | None = None

    @property
    def only_defines(self) -> bool:
        return bool(self.definitions) and self.fault is None and not self.tex.strip()


class _Refused(ValueError):
    def __init__(self, fault: Fault) -> None:
        self.fault = fault
        super().__init__(fault.value)


@dataclass(slots=True)
class _Group:
    """An open group of the formula, and how many arguments the command before the next token still takes."""

    closing: str = ""
    owed: int = 0
    option: bool = False


def _argument(rest: list[str], *, closing: str = "}") -> list[str]:
    """Take the next group or single token off REST, whose end comes first."""
    while rest and rest[-1].isspace():
        rest.pop()
    if not rest or rest[-1] == "}":
        raise _Refused(Fault.NO_ARGUMENT)
    token = rest.pop()
    if closing == "}" and token != "{":
        return [token]
    taken: list[str] = []
    depth = 0
    while rest:
        token = rest.pop()
        if token == closing and depth == 0:
            return taken
        depth += (token == "{") - (token == "}")
        taken.append(token)
    raise _Refused(Fault.NO_ARGUMENT)


def _put_in(macro: Macro, rest: list[str], room: int) -> list[str]:
    """The body of MACRO with its arguments, which are taken off REST. ROOM is what the formula may still grow."""
    given: list[list[str]] = []
    if macro.default is not None:
        ahead = next((token for token in reversed(rest) if not token.isspace()), "")
        given.append(_argument(rest, closing="]") if ahead == "[" else _TOKEN.findall(macro.default))
    while len(given) < macro.arity:
        given.append(_argument(rest))
    lengths = [sum(map(len, tokens)) for tokens in given]
    out: list[str] = []
    tokens = iter(_TOKEN.findall(macro.body))
    for token in tokens:
        number = int(next(tokens)) - 1 if token == "#" else None
        room -= len(token) if number is None else lengths[number]
        if room < 0:
            raise _Refused(Fault.TOO_LONG)
        out.extend((token,) if number is None else given[number])
    return out


def _first_command(tokens: list[str]) -> int:
    """How many of TOKENS are one built-in command with all of its arguments; 0 when they do not start so."""
    at = next((index for index, token in enumerate(tokens) if not token.isspace()), len(tokens))
    owed = _ARGUMENTS.get(tokens[at], 0) if at < len(tokens) else 0
    if not owed:
        return 0
    rest = tokens[:at:-1]
    try:
        ahead = next((token for token in reversed(rest) if not token.isspace()), "")
        if tokens[at] in _OPTIONAL and ahead == "[":
            _argument(rest, closing="]")
        for _ in range(owed):
            _argument(rest)
    except _Refused:
        return 0
    return len(tokens) - len(rest)


def _expanded(source: str, scope: Scope) -> str:
    rest = _TOKEN.findall(source)[::-1]
    out: list[str] = []
    groups = [_Group()]
    steps, room = 0, LIMITS.macro_expanded_chars_max
    script, last = False, ""
    while rest:
        token = rest.pop()
        group = groups[-1]
        if token in _FORBIDDEN:
            raise _Refused(Fault.UNUSABLE)
        if token in scope:
            if group.owed:
                rest += ["}", token, "{"]
                continue
            macro = scope.meaning(token)
            if isinstance(macro, Fault):
                raise _Refused(macro)
            steps += 1
            if steps > LIMITS.macro_expansions_max:
                raise _Refused(Fault.TOO_LONG)
            if token[-1] in _LETTERS and rest and rest[-1].isspace():
                rest.pop()
            body = _put_in(macro, rest, room)
            room -= sum(map(len, body))
            if script and (length := _first_command(body)):
                body = ["{", *body[:length], "}", *body[length:]]
            rest += reversed(body)
            continue
        if out and token[0] in _LETTERS and out[-1][0] == "\\" and out[-1][-1] in _LETTERS:
            out.append(" ")
        out.append(token)
        if token.isspace():
            continue
        last, before = token, last
        script = token in {"^", "_"}
        if token == "{" or (token == "[" and group.option):
            groups.append(_Group("}" if token == "{" else "]"))
        elif token == group.closing:
            groups.pop()
            if token == "}" and groups[-1].owed:
                groups[-1].owed -= 1
            groups[-1].option = False
        elif token in _ARGUMENTS:
            group.owed, group.option = _ARGUMENTS[token], token in _OPTIONAL
        elif group.owed and not (token == "*" and before in _STARRED):
            group.owed, group.option = group.owed - 1, False
    return "".join(out)


@lru_cache(maxsize=LIMITS.formulas_cached_max)
def _read(source: str, scope: Scope, owner: Owner) -> Expansion:
    defined = definitions(source)
    parts: list[str] = []
    at, fault = 0, None
    try:
        for one in defined:
            parts.append(_expanded(source[at:one.start], scope.for_text(source)))
            scope, at = scope.with_definition(one, owner), one.end
            if one.macro is None:
                raise _Refused(Fault.UNUSABLE)
        parts.append(_expanded(source[at:], scope.for_text(source)))
    except _Refused as refused:
        fault = refused.fault
    return Expansion(source if fault else "".join(parts), defined, fault)


def expand(source: str, scope: Scope = NO_MACROS, owner: Owner = Owner.AGENT) -> Expansion:
    """The formula SOURCE as it reads with the macros of SCOPE and its own; its definitions are OWNER's."""
    if "\\" not in source or (not scope and _DEFINING.isdisjoint(_CONTROL.findall(source))):
        return Expansion(source)
    used = scope.for_text(source)
    if not used and _DEFINING.isdisjoint(_CONTROL.findall(source)):
        return Expansion(source)
    return _read(source, used, owner)


@lru_cache(maxsize=1)
def manuscript_scope(sources: tuple[str, ...]) -> Scope:
    """What the files of a manuscript define, wherever they do."""
    scope = NO_MACROS
    for source in sources:
        scope = scope.with_all(_definitions(_COMMENT.sub("", source)), Owner.SHARED)
    return scope
