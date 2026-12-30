"""Offline BibTeX parser, search, and safe citation macro builder (§9.2)."""

from __future__ import annotations

import re
from typing import Any

from .limits import LIMITS
from .limits_python import LIMITS as PY_LIMITS
from .notebook_paper import PaperError, decode, scan
from .notebook_project import NotebookProject

__all__ = ["bib_cite", "bib_search", "parse_bib", "project_bib"]

_SAFE_BIB_KEY = re.compile(r"[A-Za-z0-9_.:+/-]{1,128}")
_CITE_COMMANDS = frozenset({"cite", "citep", "citet", "autocite", "parencite", "textcite"})
_MAX_BIB_ENTRIES = LIMITS.notebook_paper_bib_max_bib_entries
NOT_TEXT = "unsupported encoding"
ENTRIES_LEFT = "entries from here on were not read"
_VENUE_FIELDS = (
    "journal",
    "journaltitle",
    "booktitle",
    "publisher",
    "institution",
    "school",
    "howpublished",
    "organization",
)


def _clean_bib_value(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw).strip()
    while len(text) >= 2 and text[0] == "{" and text[-1] == "}":
        depth = 0
        wrapped = True
        for idx, ch in enumerate(text):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and idx < len(text) - 1:
                    wrapped = False
                    break
        if not wrapped or depth != 0:
            break
        text = text[1:-1].strip()
    return text.replace("{", "").replace("}", "").replace("~", " ")


def _read_bib_atom(
    text: str, pos: int, n: int, strings: dict[str, str]
) -> tuple[str | None, int, str | None]:
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n:
        return None, pos, "unexpected end of file"
    ch = text[pos]
    if ch == "{":
        depth = 1
        start = pos + 1
        pos += 1
        while pos < n and depth > 0:
            if text[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            if text[pos] == "{":
                depth += 1
            elif text[pos] == "}":
                depth -= 1
            pos += 1
        if depth != 0:
            return None, pos, "unterminated braced value"
        return text[start : pos - 1], pos, None
    if ch == '"':
        depth = 0
        start = pos + 1
        pos += 1
        while pos < n:
            if text[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            if text[pos] == "{":
                depth += 1
            elif text[pos] == "}" and depth > 0:
                depth -= 1
            elif text[pos] == '"' and depth == 0:
                return text[start:pos], pos + 1, None
            pos += 1
        return None, pos, "unterminated quoted value"
    start = pos
    while pos < n and text[pos] not in ",})\r\n#":
        pos += 1
    token = text[start:pos].strip()
    if not token:
        return None, pos, "empty field value"
    return strings.get(token.casefold(), token), pos, None


_MAX_BIB_ATOMS = PY_LIMITS.bib_atoms
_MAX_BIB_VALUE_CHARS = PY_LIMITS.bib_value_chars
_MAX_BIB_STRINGS = PY_LIMITS.bib_strings
_MAX_BIB_STRING_TOTAL_CHARS = PY_LIMITS.bib_string_total_chars


def _read_bib_value(
    text: str, pos: int, n: int, strings: dict[str, str]
) -> tuple[str | None, int, str | None]:
    parts: list[str] = []
    total_chars = 0
    while True:
        if len(parts) >= _MAX_BIB_ATOMS:
            return None, pos, "bibtex value exceeds maximum concatenation atoms"
        atom, pos, err = _read_bib_atom(text, pos, n, strings)
        if err is not None:
            return None, pos, err
        assert atom is not None
        total_chars += len(atom)
        if total_chars > _MAX_BIB_VALUE_CHARS:
            return None, pos, "bibtex value exceeds maximum expanded length"
        parts.append(atom)
        while pos < n and text[pos].isspace():
            pos += 1
        if pos < n and text[pos] == "#":
            pos += 1
            continue
        return "".join(parts), pos, None


def parse_bib(text: str, source: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse BibTeX entries offline, surfacing malformed fragments as warnings."""
    entries: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    strings: dict[str, str] = {}
    strings_total_chars = 0
    n = len(text)
    pos = 0
    while pos < n and len(entries) < _MAX_BIB_ENTRIES:
        at = text.find("@", pos)
        if at < 0:
            break
        line = text.count("\n", 0, at) + 1
        cur = at + 1
        while cur < n and text[cur].isspace():
            cur += 1
        type_start = cur
        while cur < n and text[cur].isalpha():
            cur += 1
        entry_type = text[type_start:cur].casefold()
        while cur < n and text[cur].isspace():
            cur += 1
        if not entry_type or cur >= n or text[cur] not in "{(":
            pos = at + 1
            continue
        open_ch = text[cur]
        close_ch = "}" if open_ch == "{" else ")"
        cur += 1
        if entry_type in {"comment", "preamble"}:
            depth = 1
            while cur < n and depth > 0:
                if text[cur] == open_ch:
                    depth += 1
                elif text[cur] == close_ch:
                    depth -= 1
                cur += 1
            pos = cur
            continue
        if entry_type == "string":
            while cur < n and text[cur].isspace():
                cur += 1
            k_start = cur
            while cur < n and text[cur] not in "=\r\n" + close_ch:
                cur += 1
            macro = text[k_start:cur].strip().casefold()
            if cur < n and text[cur] == "=":
                val, cur, err = _read_bib_value(text, cur + 1, n, strings)
                if err is None and macro and val is not None:
                    prev_len = len(strings.get(macro, ""))
                    next_total = strings_total_chars - prev_len + len(val)
                    if (macro not in strings and len(strings) >= _MAX_BIB_STRINGS) or next_total > _MAX_BIB_STRING_TOTAL_CHARS:
                        warnings.append({"path": source, "line": line, "detail": "bibtex @string table limit exceeded"})
                    else:
                        strings[macro] = val
                        strings_total_chars = next_total
                elif err is not None:
                    warnings.append({"path": source, "line": line, "detail": err})
            end = text.find(close_ch, cur)
            pos = end + 1 if end >= 0 else n
            continue
        while cur < n and text[cur].isspace():
            cur += 1
        key_start = cur
        while cur < n and text[cur] not in ",\r\n" + close_ch:
            cur += 1
        key = text[key_start:cur].strip()
        if not key or cur >= n or text[cur] != ",":
            warnings.append({"path": source, "line": line, "detail": "malformed entry header"})
            nxt = text.find("\n@", at + 1)
            pos = nxt + 1 if nxt >= 0 else n
            continue
        cur += 1
        fields: dict[str, str] = {}
        entry_ok = True
        while cur < n:
            while cur < n and (text[cur].isspace() or text[cur] == ","):
                cur += 1
            if cur >= n:
                warnings.append({"path": source, "line": line, "detail": "unterminated entry"})
                entry_ok = False
                break
            if text[cur] == close_ch:
                cur += 1
                break
            if text[cur] == "@" and (cur == 0 or text[cur - 1] == "\n"):
                warnings.append(
                    {"path": source, "line": line, "detail": "unclosed entry before next @"}
                )
                entry_ok = False
                break
            f_start = cur
            while cur < n and text[cur] not in "=\r\n" + close_ch:
                cur += 1
            field_name = text[f_start:cur].strip().casefold()
            if cur >= n or text[cur] != "=" or not field_name:
                warnings.append(
                    {
                        "path": source,
                        "line": text.count("\n", 0, f_start) + 1,
                        "detail": "malformed field",
                    }
                )
                nxt = text.find("\n@", f_start + 1)
                cur = nxt + 1 if nxt >= 0 else n
                entry_ok = False
                break
            val, cur, err = _read_bib_value(text, cur + 1, n, strings)
            if err is not None or val is None:
                warnings.append(
                    {
                        "path": source,
                        "line": text.count("\n", 0, f_start) + 1,
                        "detail": err or "invalid value",
                    }
                )
                nxt = text.find("\n@", f_start + 1)
                cur = nxt + 1 if nxt >= 0 else n
                entry_ok = False
                break
            fields[field_name] = _clean_bib_value(val)
        if entry_ok or fields:
            venue = next((fields[k] for k in _VENUE_FIELDS if fields.get(k)), "")
            entries.append(
                {
                    "key": key,
                    "entry_type": entry_type,
                    "title": fields.get("title", ""),
                    "author": fields.get("author", "") or fields.get("editor", ""),
                    "year": fields.get("year", ""),
                    "venue": venue,
                    "source": source,
                    "line": line,
                }
            )
        pos = cur
    if len(entries) >= _MAX_BIB_ENTRIES and (left := text.find("@", pos)) >= 0:
        warnings.append({"path": source, "line": text.count("\n", 0, left) + 1, "detail": ENTRIES_LEFT})
    return entries, warnings


def project_bib(
    files: dict[str, bytes],
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    bib_files: list[str] = []
    for path in sorted(files):
        if not path.lower().endswith(".bib"):
            continue
        bib_files.append(path)
        try:
            text = decode(files[path])
        except PaperError:
            warnings.append({"path": path, "line": 1, "detail": NOT_TEXT})
            continue
        parsed, file_warnings = parse_bib(text, source=path)
        entries.extend(parsed)
        warnings.extend(file_warnings)
    return entries, bib_files, warnings


def bib_search(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    """Search parsed local .bib entries by key, title, author, year, or venue."""
    query = params.get("query", "")
    if not isinstance(query, str) or len(query) > 512 or "\0" in query:
        raise PaperError("invalid bibliography query")
    limit = params.get("limit", 100)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise PaperError("invalid bibliography limit")
    entries, bib_files, warnings = project_bib(scan(project))
    terms = [term for term in query.casefold().split() if term]
    if terms:
        matched = [
            item
            for item in entries
            if all(
                term
                in " ".join(
                    (
                        item["key"],
                        item["title"],
                        item["author"],
                        item["year"],
                        item["venue"],
                        item["entry_type"],
                    )
                ).casefold()
                for term in terms
            )
        ]
    else:
        matched = list(entries)
    matched.sort(
        key=lambda item: (-(int(item["year"]) if item["year"].isdigit() else 0), item["key"].casefold())
    )
    return {
        "entries": matched[:limit],
        "total": len(matched),
        "files": bib_files,
        "warnings": warnings,
    }


def bib_cite(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    """Validate a citation key against project .bib files and return a safe \\cite macro."""
    key = params.get("key")
    if not isinstance(key, str) or not _SAFE_BIB_KEY.fullmatch(key) or ".." in key:
        raise PaperError("unsafe or invalid citation key")
    command = params.get("command", "cite")
    if command not in _CITE_COMMANDS:
        raise PaperError("unsupported citation command")
    entries, _, _ = project_bib(scan(project))
    match = next((item for item in entries if item["key"] == key), None)
    if match is None:
        raise PaperError(f"unknown citation key: {key}")
    return {"key": key, "command": command, "latex": f"\\{command}{{{key}}}", "entry": match}
