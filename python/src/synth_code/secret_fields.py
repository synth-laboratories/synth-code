"""Finds secrets by the name of their field: ``DB_PASS=…``, ``"client_secret": "…"``, ``--api-key …``.

The name decides, whatever the value looks like, so ordinary words can be found too ("the password = a word").
That is why a finding has an identity: the person who sees it can let those exact words go.
"Token" and "secret" are daily words of research. Alone in a sentence they count only before something that looks
like a key, and the type of a parameter is no value.
"""

from __future__ import annotations

import hashlib
import itertools
import re
from collections.abc import Iterator
from dataclasses import dataclass

from .limits import LIMITS
from .redact import Masked, SecretKind

__all__ = ("HIDDEN", "REMOVED", "FieldSecret", "field_secrets", "replaced", "without_any_secret", "without_secrets")

REMOVED, HIDDEN = "[redacted:secret]", "••••"
_MARKED = re.compile(r"(?i:\[redacted:\w+\])|••••")
# A field is a secret when its name ends with one of these. Case, `_`, `-`, `.` and a number at the end do not count.
_NAMES = tuple(f" {name}" for name in (
    "password", "passwords", "passwd", "passphrase", "pwd", "secret", "secrets", "token", "apikey", "authorization",
    "credential", "credentials", "api key", "secret key", "access key", "private key", "signing key", "encryption key",
))
# Daily words. Joined to others (`client_secret`, `API_TOKEN`), in quotes or before a string they are strict names.
_DAILY = frozenset({"secret", "secrets", "token", "credential", "credentials"})
_DAILY_KEY = re.compile(r"(?:[Ss]ecret|[Pp]rivate|[Aa]ccess|[Ss]igning|[Ee]ncryption) key")
_LINE_START = re.compile(r"[ \t]*(?:export[ \t]+)?")
# Names whose words are written together, as shells and settings have them.
_JOINED = re.compile(
    r"(?i:[a-z0-9]*(?:password|passwd|passphrase))\d*"
    r"|[A-Z0-9_]*(?:PASSWORD|PASSWD|APIKEY|SECRET|TOKEN|KEY)"
    r"_(?:PROD|PRODUCTION|DEV|STAGING|STAGE|TEST|LIVE|MAIN|OLD|NEW|\d+)"
    r"|[A-Z0-9_]*(?:APIKEY|SECRET|TOKEN)\d*"
    r"|(?!(?:BY|COM|SUR|TRES)PASS)[A-Z]{2,}PASS"
    r"|(?!(?:PRIMARY|FOREIGN|PUBLIC|SORT|CACHE|GROUP|PARTITION|INDEX|UNIQUE)_KEY)"
    r"[A-Z0-9_]+_KEY")
_PASSWORD = re.compile(r"(?i)[a-z0-9_]*(?:password|passwd|passphrase)\Z")
# Ordinary words alone. They count as the end of a longer name, as in DB_PASS.
_ENDINGS = frozenset({"pass"})
_FIELD = re.compile(
    r"(?P<quote>\\*[\"'`])(?P<name>[A-Za-z0-9_.$-]{1,64}(?: [A-Za-z0-9_-]{1,32})?)(?P=quote)\]?[ \t]*\Z"
    r"|(?P<bare>[A-Za-z0-9_.$-]{1,64}(?: [A-Za-z0-9_-]{1,32})?)[ \t]*\Z")
_SEPARATOR = re.compile(r"=>|:=|={1,3}|(?<!:)::(?=[^\s:])|(?<!:):(?!:|//)|(?<![\w-])--[A-Za-z][\w-]{0,64}(?=[ \t]+[^\s-])")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_GAP = re.compile(r"[ \t]*(?:\r?\n[ \t]+)?")
# The name ends its line, and the next line begins without a space.
_LINE_END = re.compile(r"[ \t]*\r?\n(?=\S)")
# A line that is a field of its own, an address or a file is no value of the line above it.
_OTHER_LINE = re.compile(r"[A-Za-z_.-]+(?::|=(?![=\s]|\Z))|.*(?:://|\w\.[A-Za-z]{1,5}\Z)")
# What follows a list or a link. Anything else shows that the bracket is a part of the value.
_AFTER_LIST = re.compile(r"[,;)}\]\"'`|(]|[.:]?(?:\s|\Z)")
_BEHIND_COLONS = re.compile(r"\S{1,256}")
_OPENING = re.compile(r"\\*[\"'`]")
_BETWEEN_FIELDS = re.compile(r"[ \t,;&]+")
_NEXT_FIELD = re.compile(r"--[A-Za-z]|\\*[\"'`]?[A-Za-z_][\w.-]*\\*[\"'`]?[ \t]*=")
_LITERAL = re.compile(r"(?:null|None|true|false|True|False)\b|\{")
_PLAIN = re.compile(r"(?:null|none|nil|true|false)(?=[ \t]*(?:[,;)}\]#&|]|\r?\n|\Z))", re.IGNORECASE)
# `if password:` in Python, and a statement below it.
_CONDITION = re.compile(r"[ \t]*(?:if|elif|while)\b")
_STATEMENT = re.compile(r"(?:return|raise|yield|continue|break|pass|assert)\b|[A-Za-z_][\w.]*(?:\(|[ \t]*[+|-]?=[ \t])")
# `password: >` in YAML: the value is on the indented lines below.
_BLOCK = re.compile(r"[>|][+-]?[ \t]*\r?\n[ \t]+(?P<lines>[^\n]*(?:\n[ \t]+[^\n]*)*)")
# The type of a parameter in Lean or Python, alone or before its default.
_TYPE = re.compile(
    r"(?:String|Nat|Int|Bool|Float|Char|ByteArray|Type|Prop|Sort|Option|List|Array|Finset|Fin|Set|Multiset|Vector"
    r"|BitVec|ZMod"
    r"|str|int|bool|bytes|float|Any|object|SecretStr|[ℕℤℝℚ])"
    r"(?:\[[^\]\n]{0,64}\])?"
    r"(?:[ \t]+(?:\([^()\n]{1,64}\)|[A-Zℕℤℝℚ][\w.]{0,31}|[a-zα-ω0-9]\b)){0,3}(?:[ \t]*[→|][^\n=]{1,64}?)?"
    r"[ \t]*(?=[),}\]=]|\r?\n|\Z)")
_DEFAULT = re.compile(r"=[ \t]*")
_CALL = re.compile(r"[A-Za-z_][\w.]*[(\[][^\"'`\n]{0,256}")
_SPACED = re.compile(r"\S+")
_FORMULA = re.compile(r"[\\^{}]|^\$|\$$")


@dataclass(frozen=True, slots=True)
class FieldSecret:
    """TEXT from START to END is the value of the field NAME."""

    start: int
    end: int
    name: str
    text: str

    @property
    def id(self) -> str:
        return hashlib.sha256(f"{self.name}\0{self.text}".encode()).hexdigest()


def _is_secret(name: str) -> bool:
    last = name.rsplit(" ", 1)[-1]
    own, words = _WORD.findall(last), _WORD.findall(name)
    if not own:
        return False
    spoken = " " + " ".join(words).lower()
    if spoken.endswith(_NAMES) or (len(own) > 1 and own[-1].lower() in _ENDINGS):
        return True
    return _JOINED.fullmatch(last.rsplit(".", 1)[-1]) is not None


def _is_daily(name: str) -> bool:
    """Whether NAME ends in a daily word that stands alone: `the token`, `$token`, and not `TOKEN` or `api_token`."""
    if _DAILY_KEY.fullmatch(name):
        return True
    last = name.rsplit(" ", 1)[-1].lstrip("$")
    return last.lower() in _DAILY and not last.isupper()


def _is_setting(text: str, word: re.Match[str]) -> bool:
    """Whether WORD, the first of a value, is all of its line and more than an ordinary word or a formula."""
    value, after = word.group(), text[word.end():word.end() + 1]
    return after in ("", "\n", "\r") and len(value) >= 8 and value[0] not in "$\\" and not value.isalpha()


def _looks_like_a_key(word: str) -> bool:
    word = word.strip("\"'`.,;:!?()[]<>")
    if len(word) < 6 or _FORMULA.search(word):
        return False
    letters, digits = any(map(str.isalpha, word)), any(map(str.isdigit, word))
    humps = sum(a.islower() and b.isupper() for a, b in itertools.pairwise(word))
    signs = any(sign in word for sign in "!@#%&*~+=")
    return (letters and (digits or signs)) or humps > 1 or (len(word) >= 24 and word.isalnum())


def _is_next_line_value(text: str, start: int, line_end: int, *, daily: bool) -> bool:
    """Whether the line at START, right below the name of a secret, is its value: one string, or one word that no prose has."""
    line = text[start:line_end].strip()
    if opening := _OPENING.match(line):
        end = _closing(line, opening.group(), opening.end(), len(line))
        inside, after = line[opening.end():end], line[end + len(opening.group()):]
        return end >= 0 and after in ("", ",", ";") and (not daily or _looks_like_a_key(inside))
    if len(line.split(maxsplit=1)) != 1 or _OTHER_LINE.match(line):
        return False
    return _looks_like_a_key(line.lstrip("#*->|")) or (not daily and len(line.strip("-_*=").replace("_", "-").split("-")) > 2)


def _is_behind_colons(text: str, start: int, name: str) -> bool:
    """Whether `NAME::…` gives a value. In code `api_key::ApiKey` names a type."""
    if _PASSWORD.search(name):
        return True
    if _is_daily(name) or not (word := _BEHIND_COLONS.match(text, start)):
        return False
    value = word.group()
    is_code = "::" in value or "(" in value or sum(map(str.isdigit, value)) < 2
    return name.rsplit(".", 1)[-1].isupper() or (len(value) >= 8 and not is_code and _looks_like_a_key(value))


def _closing(text: str, quote: str, start: int, line_end: int) -> int:
    """Where the string that QUOTE opened before START ends, or -1. An escaped quote is part of the string."""
    at = text.find(quote, start, line_end)
    while at > start and text[at - 1] == "\\":
        at = text.find(quote, at + len(quote), line_end)
    return at


def _default(text: str, start: int, line_end: int) -> int | None:
    """Where the string or the key begins that the parameter whose type ends at START has by itself. Code names no secret."""
    if not (sign := _DEFAULT.match(text, start, line_end)):
        return None
    start = sign.end()
    if call := _CALL.match(text, start, line_end):
        return call.end() if _OPENING.match(text, call.end(), line_end) else None
    word = _SPACED.match(text, start, line_end)
    return start if _OPENING.match(text, start) or word and _looks_like_a_key(word.group()) else None


def _value(text: str, start: int, line_end: int, *, quoted_name: bool, around: str | None) -> tuple[int, int]:
    """The value at START: a string to its closing quote, or the rest of the line up to what clearly is no part of it."""
    if opening := _OPENING.match(text, start, line_end):
        end = _closing(text, opening.group(), opening.end(), line_end)
        if end >= 0:
            return opening.end(), end
        start = opening.end()
    elif block := _BLOCK.match(text, start):
        return block.start("lines"), block.start("lines") + len(block["lines"].rstrip())
    elif text.startswith("[", start) and not _MARKED.match(text, start):
        end = text.find("]", start, line_end)
        if end < 0 or quoted_name or _AFTER_LIST.match(text, end + 1):
            return start + 1, line_end if end < 0 else end
    elif quoted_name and _LITERAL.match(text, start, line_end):
        return start, start
    end = line_end
    # Each gap is read once: a line can be all spaces.
    end = next((gap.start() for gap in _BETWEEN_FIELDS.finditer(text, start, end) if _NEXT_FIELD.match(text, gap.end(), end)), end)
    for stop in (around, *(",}]" if quoted_name else "")):
        if stop and (at := text.find(stop, start, end)) >= 0:
            end = at
    return start, start + len(text[start:end].rstrip())


def field_secrets(text: str) -> Iterator[FieldSecret]:
    """The values in TEXT whose field name says that they are secret, in order. A value already replaced is none."""
    # Before PLAIN_UNTIL nothing looks like a key, so a line is searched once.
    at = line = seen = counted = plain_until = 0
    quotes = {'"': 0, "`": 0}
    while found := _SEPARATOR.search(text, at):
        at = found.end()
        flag = found.group().startswith("--")
        if (new_line := text.rfind("\n", seen, found.start())) >= 0:
            line = counted = new_line + 1
            quotes = dict.fromkeys(quotes, 0)
        seen = found.start()
        if flag:
            name, quoted_name, name_start = found.group().removeprefix("--"), False, found.start()
        else:
            field = _FIELD.search(text[max(line, found.start() - LIMITS.notebook_secret_field_name_chars_max):found.start()])
            if field is None:
                continue
            name, quoted_name = field["name"] or field["bare"], field["quote"] is not None
            name_start = max(line, found.start() - LIMITS.notebook_secret_field_name_chars_max) + field.start()
        if not quoted_name and not flag and not _is_secret(name) and text[max(0, name_start - 1):name_start + 1] in ("\\n", "\\r", "\\t"):
            # The letter belongs to an escaped line break before the name.
            name, name_start = name[1:], name_start + 1
        if not _is_secret(name) or (found.group() == "::" and not _is_behind_colons(text, at, name)):
            continue
        for quote in quotes:
            quotes[quote] += text.count(quote, counted, name_start)
        counted = max(counted, name_start)
        around = next((quote for quote, count in quotes.items() if count % 2), None)
        below = _LINE_END.match(text, at)
        start = (below or _GAP.match(text, at)).end()
        line_end = text.find("\n", start)
        line_end = len(text) if line_end < 0 else line_end
        if not quoted_name and _PLAIN.match(text, start):
            continue
        if found.group() == ":" and "\n" in text[at:start] and _CONDITION.match(text, line) and _STATEMENT.match(text, start):
            continue
        if not quoted_name and found.group() == ":" and (kind := _TYPE.match(text, start)) and not any(
                map(_looks_like_a_key, kind.group().split())):
            if (default := _default(text, kind.end(), line_end)) is None:
                continue
            start = default
        daily = not flag and not quoted_name and _is_daily(name)
        if below:
            if not _is_next_line_value(text, start, line_end, daily=daily):
                continue
            daily = False
        if daily and _LINE_START.fullmatch(text, line, name_start) and (word := _SPACED.match(text, start)):
            # A line of settings: `secret: correct-horse-battery`. One plain word is still prose.
            daily = not _is_setting(text, word)
        if daily and start < plain_until and not _OPENING.match(text, start):
            continue
        begin, end = _value(text, start, line_end, quoted_name=quoted_name, around=around)
        if daily and begin == start:
            keys = [word.end() for word in _SPACED.finditer(text, begin, end) if _looks_like_a_key(word.group())]
            if not keys:
                plain_until = end
                continue
            end = keys[-1]
        if flag and text[start:begin] == "":
            end = start + len(text[start:end].split(maxsplit=1)[0]) if text[start:end].strip() else start
        if end - begin < LIMITS.notebook_secret_field_value_chars_min or _MARKED.match(text, begin):
            continue
        yield FieldSecret(begin, end, name.strip(), text[begin:end])
        at = end


def replaced(text: str, mark: str, keep: frozenset[str] = frozenset()) -> tuple[str, list[FieldSecret]]:
    """TEXT with MARK in place of each value, and those values. The person lets the ones in KEEP go."""
    found = [item for item in field_secrets(text) if item.id not in keep]
    parts, at = [], 0
    for item in found:
        parts += [text[at:item.start], mark]
        at = item.end
    return "".join([*parts, text[at:]]), found


def without_secrets(text: str, mark: str) -> str:
    """TEXT without any secret that has the look of a key or the name of one. The kind goes in the braces of MARK."""
    return _shared(text, mark).text


def without_any_secret(text: str, mark: str) -> str:
    """TEXT without what sharing a notebook hides and without what the screen hides.

    The screen also hides a value whose field only has a secret's word somewhere in its name. A notebook keeps those,
    because code with a hidden part does not run; in a conversation a hidden word costs less than a secret that is seen.
    """
    screen = Masked(text)
    screen.hide_all(mark)
    return screen.joined(_shared(text, mark))


def _shared(text: str, mark: str) -> Masked:
    masked = Masked(text)
    masked.hide_shapes(mark)
    masked.hide([(item.start, item.end) for item in field_secrets(masked.text)], mark.format(SecretKind.ASSIGNMENT))
    return masked
