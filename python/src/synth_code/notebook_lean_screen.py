"""Refuse Lean source that could run code while it is checked, or skip the kernel.

A check compiles the source, then a separate program replays it through the kernel. That
program can only be trusted with what the source claims if the source had no way to act on
the compiler. This screen keeps commands, attributes and options to those that only state
definitions, proofs and display preferences.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .limits import LIMITS
from .notebook_lean_lexer import Scan, TheoryError, Token, scan
from .notebook_limited import cut_text

__all__ = ("DialectError", "DialectRefusal", "ModuleImport", "declares_notation", "screen")


class DialectRefusal(StrEnum):
    CODE_EXECUTION = "lean_code_execution"
    KERNEL_BYPASS = "lean_kernel_bypass"
    COMPILER_TRUST = "lean_compiler_trust"
    PLACEHOLDER = "lean_placeholder_tactic"
    COMMAND = "lean_command_unsupported"
    ATTRIBUTE = "lean_attribute_unsupported"
    OPTION = "lean_option_unsupported"
    NOTATION = "lean_notation_token_unsupported"
    INTERPOLATION = "lean_interpolated_string_unsupported"
    AMBIGUOUS = "lean_token_ambiguous"
    MODULE_SYSTEM = "lean_module_system_unsupported"
    IMPORT_SYNTAX = "lean_import_syntax_unsupported"
    IMPORT_UNAVAILABLE = "lean_import_unavailable"
    SHADOWED_LIBRARY = "lean_module_shadows_library"


@dataclass(frozen=True, slots=True)
class ModuleImport:
    module: str
    line: int


class DialectError(TheoryError):
    """A typed refusal. The text uses Lean's own ``file:line:column`` diagnostic form."""

    def __init__(self, code: DialectRefusal, detail: str, *, file: str, line: int, column: int):
        self.code, self.detail = code, detail
        self.file, self.line, self.column = file, line, column
        super().__init__(f"{file}:{line}:{column}: refused: {detail}")


# Words that run code during elaboration, or name the machinery and effects such code needs.
_EXECUTION_WORDS = frozenset(
    "elab elab_rules elab_stx_quot macro macro_rules syntax binder_predicate run_cmd run_elab "
    "run_meta run_tac by_elab initialize simproc dsimproc cbv_simproc simproc_decl "
    "dsimproc_decl cbv_simproc_decl grind_propagator tactic_extension def_eval_config_item "
    "set_library_suggestions show_panel_widgets test_extern IO BaseIO EIO Lean".split()
)
# Command families that install elaborators, options or attributes.
_EXECUTION_FAMILIES = re.compile(r"(?:declare|register|builtin)_[\w?]+")
_EXECUTION_TERMS = frozenset(
    "eval elabToSyntax html jsx mk_rpc_widget compile_def compile_inductive".split()
)
# A proof that rests on these is one the compiler vouches for, not the kernel.
_COMPILER_TRUST_WORDS = frozenset("native_decide ofReduceBool ofReduceNat trustCompiler".split())
_BYPASS_WORDS = frozenset(
    "unsafe extern implemented_by csimp native reduceBool reduceNat unsafeCast unsafeIO "
    "unsafeBaseIO unsafeEIO skipKernelTC addDeclWithoutChecking".split()
)
_ATTRIBUTES = frozenset(
    "simp simps norm_cast push_cast ext gcongr mono fun_prop continuity measurability refl symm "
    "trans congr instance default_instance class reducible semireducible irreducible "
    "instance_reducible implicit_reducible expose inline "
    "noinline always_inline specialize nospecialize match_pattern elab_as_elim "
    "induction_eliminator cases_eliminator inherit_doc deprecated nolint to_additive to_dual "
    "reassoc elementwise grind push pp_nodot mfld_simps field_simps bound".split()
)
_OPTIONS = re.compile(
    r"maxHeartbeats|maxRecDepth|autoImplicit|relaxedAutoImplicit|Elab\.async|"
    r"warn\.classDefReducibility|"
    r"(?:synthInstance|linter|pp)(?:\.[A-Za-z][\w']*)+"
)
_NOTATION_WORDS = frozenset("notation notation3 infix infixl infixr prefix postfix".split())
_READING_COMMANDS = frozenset({"check", "print", "synth"})
# Lean matches the longest known token, so `#evalx` still starts `#eval`.
_COMMAND_PREFIXES = (
    "aesop", "check_", "conv", "count_heartbeats", "discr_tree", "dump_", "erase_", "eval",
    "exit", "explode", "find", "grind_", "guard", "help", "html", "import", "info", "instances",
    "leansearch", "lint", "long_", "loogle", "min_imports", "moogle", "norm_num", "parse",
    "print_", "push", "redundant", "reduce", "ring", "sample", "search", "show_", "simp",
    "statesearch", "string_diagram", "test", "trans_", "unfold", "version", "where", "widget",
)  # fmt: skip
_IMPORT = re.compile(r"(?m)^\s*(?:public[ \t]+)?import\s+([A-Za-z_][\w']*(?:\.[A-Za-z_][\w']*)*)[ \t\r]*$")
_ATTRIBUTE_ENTRY = re.compile(r"(?:(?:local|scoped)\s+)?-?\s*([A-Za-z_][\w.]*)[!?]?(?![\w.])")
_NESTED_ATTRIBUTES = re.compile(r"\(\s*attr\s*:=")
_TOKEN_LEAKS = re.compile(r"[\"'\\«»]|--|/-|-/|[-/]\Z|r#+\Z")
_CLOSING = {"(": ")", "[": "]", "{": "}", "⟨": "⟩"}


@dataclass(frozen=True, slots=True)
class _Source:
    file: str
    text: str
    scan: Scan

    def refuse(self, code: DialectRefusal, detail: str, offset: int) -> DialectError:
        line_start = self.text.rfind("\n", 0, offset) + 1
        line = self.text.count("\n", 0, offset) + 1
        return DialectError(code, detail, file=self.file, line=line, column=offset - line_start)


def _is_word(token: Token, words: frozenset[str]) -> bool:
    return len(token.components) == 1 and token.components[0] in words


def _closing(source: _Source, opening: int) -> int:
    """Offset of the bracket that closes the one at ``opening``."""
    expected: list[str] = []
    for offset in range(opening, len(source.scan.masked)):
        character = source.scan.masked[offset]
        if character in _CLOSING:
            expected.append(_CLOSING[character])
        elif expected and character == expected[-1]:
            expected.pop()
            if not expected:
                return offset
    raise source.refuse(DialectRefusal.ATTRIBUTE, "attribute list is not closed", opening)


def _entries(masked: str, start: int, end: int) -> list[tuple[int, int]]:
    parts = []
    depth = 0
    begin = start
    for offset in range(start, end):
        character = masked[offset]
        if character in _CLOSING:
            depth += 1
        elif character in _CLOSING.values():
            depth -= 1
        elif character == "," and depth == 0:
            parts.append((begin, offset))
            begin = offset + 1
    return [*parts, (begin, end)]


def _screen_attributes(source: _Source, start: int, end: int) -> None:
    masked = source.scan.masked
    for begin, finish in _entries(masked, start, end):
        while begin < finish and masked[begin].isspace():
            begin += 1
        entry = _ATTRIBUTE_ENTRY.match(masked, begin, finish)
        name = entry.group(1) if entry else cut_text(masked[begin:finish].strip(), LIMITS.notebook_lean_name_chars)
        if name not in _ATTRIBUTES:
            raise source.refuse(DialectRefusal.ATTRIBUTE, f"attribute {name}", begin)
        for nested in _NESTED_ATTRIBUTES.finditer(masked, begin, finish):
            _screen_attributes(source, nested.end(), _closing(source, nested.start()))


def _attribute_lists(source: _Source) -> list[int]:
    """Offsets of the opening brackets of every attribute list."""
    masked = source.scan.masked
    found = [match.end() - 1 for match in re.finditer(r"@\[", masked)]
    for token in source.scan.tokens:
        if _is_word(token, frozenset({"attribute"})):
            opening = re.compile(r"\s*\[").match(masked, token.end)
            if opening is None:
                raise source.refuse(DialectRefusal.ATTRIBUTE, "attribute syntax", token.start)
            found.append(opening.end() - 1)
    return found


def _screen_options(source: _Source) -> None:
    tokens = source.scan.tokens
    for index, token in enumerate(tokens):
        if not _is_word(token, frozenset({"set_option"})):
            continue
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if following is None or source.scan.masked[token.end : following.start].strip():
            raise source.refuse(DialectRefusal.OPTION, "option syntax", token.start)
        name = ".".join(following.components)
        if not _OPTIONS.fullmatch(name):
            raise source.refuse(DialectRefusal.OPTION, f"option {name}", following.start)


def _screen_words(source: _Source, imports: frozenset[int]) -> None:
    for token in source.scan.tokens:
        words = frozenset(token.components)
        if token.start in imports:
            continue
        if found := words & _EXECUTION_WORDS:
            raise source.refuse(DialectRefusal.CODE_EXECUTION, min(found), token.start)
        if len(words) == 1 and _EXECUTION_FAMILIES.fullmatch(token.components[0]):
            raise source.refuse(DialectRefusal.CODE_EXECUTION, token.components[0], token.start)
        if _is_word(token, _EXECUTION_TERMS) and source.scan.masked.startswith("%", token.end):
            detail = f"{token.components[0]}%"
            raise source.refuse(DialectRefusal.CODE_EXECUTION, detail, token.start)
        if found := words & _COMPILER_TRUST_WORDS:
            raise source.refuse(DialectRefusal.COMPILER_TRUST, min(found), token.start)
        if words == {"native"} and source.scan.masked.startswith("+", max(0, token.start - 1)):
            raise source.refuse(DialectRefusal.COMPILER_TRUST, "+native", token.start)
        if found := words & _BYPASS_WORDS:
            raise source.refuse(DialectRefusal.KERNEL_BYPASS, min(found), token.start)
        if words == {"admit"}:
            raise source.refuse(DialectRefusal.PLACEHOLDER, "admit", token.start)
        if found := words & {"meta", "prelude"}:
            raise source.refuse(DialectRefusal.MODULE_SYSTEM, min(found), token.start)


def _screen_commands(source: _Source) -> None:
    masked = source.scan.masked
    for match in re.finditer(r"#([A-Za-z_]*)", masked):
        word = match.group(1)
        line_start = masked.rfind("\n", 0, match.start()) + 1
        starts_line = not masked[line_start : match.start()].strip()
        if word in _READING_COMMANDS:
            continue
        # A word of two or more lowercase letters that opens a line reads as a command.
        opens_command = starts_line and len(word) > 1 and word[0].islower()
        if word.startswith(_COMMAND_PREFIXES) or opens_command:
            raise source.refuse(DialectRefusal.COMMAND, f"#{word}", match.start())


def _notation_regions(source: _Source) -> list[tuple[int, int]]:
    regions = []
    for token in source.scan.tokens:
        if _is_word(token, _NOTATION_WORDS):
            arrow = source.scan.masked.find("=>", token.end)
            if arrow == -1:
                raise source.refuse(DialectRefusal.NOTATION, "notation syntax", token.start)
            regions.append((token.end, arrow))
    return regions


def _screen_strings(source: _Source) -> None:
    regions = _notation_regions(source)
    for literal in source.scan.strings:
        if not any(start <= literal.start < end for start, end in regions):
            if "{" in literal.text and not literal.raw:
                raise source.refuse(DialectRefusal.INTERPOLATION, "string with {", literal.start)
            continue
        symbol = literal.text.strip()
        # A notation token joins Lean's token table. One that ends in letters after a symbol,
        # or contains a comment or quote mark, would hide the text that follows it from `scan`.
        leaks = _TOKEN_LEAKS.search(symbol) is not None
        if not leaks:
            words = scan(symbol).tokens
            leaks = bool(words) and words[-1].end == len(symbol) and words[-1].start > 0
        if not symbol or leaks:
            raise source.refuse(DialectRefusal.NOTATION, f"notation {cut_text(symbol, LIMITS.notebook_lean_name_chars)}", literal.start)


def screen(file: str, text: str) -> tuple[ModuleImport, ...]:
    """Return what ``text`` imports, or raise the first refusal."""
    source = _Source(file, text, scan(text))
    masked = source.scan.masked
    if source.scan.ambiguous:
        raise source.refuse(DialectRefusal.AMBIGUOUS, "token boundary", source.scan.ambiguous[0])
    found = list(_IMPORT.finditer(masked))
    keywords = [token for token in source.scan.tokens if "import" in token.components]
    accepted = {masked.index("import", match.start()) for match in found}
    for token in keywords:
        if token.start not in accepted:
            raise source.refuse(DialectRefusal.IMPORT_SYNTAX, "import syntax", token.start)
    _screen_words(source, frozenset(match.start(1) for match in found))
    _screen_commands(source)
    _screen_options(source)
    _screen_strings(source)
    for opening in _attribute_lists(source):
        _screen_attributes(source, opening + 1, _closing(source, opening))
    return tuple(
        ModuleImport(match.group(1), text.count("\n", 0, match.start(1)) + 1) for match in found
    )


def declares_notation(text: str) -> bool:
    """Whether importing the module can change how Lean reads or prints terms."""
    return any(_is_word(token, _NOTATION_WORDS) for token in scan(text).tokens)
