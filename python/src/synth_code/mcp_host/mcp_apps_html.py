"""Serialize MCP documents inside one host-owned HTML shell."""

from __future__ import annotations

import html as html_lib
import math
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Final

from .refusal import Code, McpRefusal, Stage

if TYPE_CHECKING:
    from .mcp_apps import McpAppCspPolicy, PinnedObjectBinding, UiResourceUri

__all__ = ("extract_html_title_and_tables", "format_fallback_cell", "wrap_app_html_with_csp")

_MISSING_CELL_TOKENS: Final = frozenset({"", "null", "none", "nan", "n/a", "unavailable", "-", "--", "\u2014"})


def format_fallback_cell(value: object, *, is_header: bool = False) -> str:
    """Format one table cell for text fallback; missing measurements become 'Unavailable', never '0'."""
    if value is None:
        return "" if is_header else "Unavailable"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and not math.isfinite(value):
        return "Unavailable"
    cleaned = " ".join(str(value).split())
    if not is_header and cleaned.casefold() in _MISSING_CELL_TOKENS:
        return "Unavailable"
    return cleaned

_MAX_APP_HTML_BYTES: Final = 512 * 1024
_ELEMENTS: Final = frozenset(
    "a abbr article aside b blockquote br button caption canvas code col colgroup data datalist "
    "dd details div dl dt em fieldset figcaption figure footer h1 h2 h3 h4 h5 h6 header hr i img "
    "input kbd label legend li main mark meter nav ol optgroup option output p pre progress s samp "
    "section select small span strong sub summary sup table tbody td textarea tfoot th thead time "
    "tr u ul var wbr script style".split()
)
_VOID: Final = frozenset("br hr img input col wbr".split())
_DROP_CONTENT: Final = frozenset(
    "iframe object svg math template noscript form title xmp noembed frameset plaintext".split()
)
_NAME: Final = re.compile(r"[a-z][a-z0-9_.:-]*")
_IMAGE_DATA: Final = re.compile(r"data:image/(?:png|jpe?g|gif|webp);base64,[a-zA-Z0-9+/=]+")


def _check_document(text: str) -> None:
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "Invalid MCP App HTML document")
    if len(text.encode("utf-8")) > _MAX_APP_HTML_BYTES:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.RESULT, "MCP App document exceeds 512 KiB")


class _Document(HTMLParser):
    """Keep app markup, inline scripts and styles. The host supplies metadata and nonces."""

    def __init__(self, policy: McpAppCspPolicy) -> None:
        super().__init__(convert_charrefs=True)
        self.policy = policy
        self.parts: list[str] = []
        self.omitted: list[str] = []
        self.raw: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = {name for name, _ in attrs}
        if tag in _DROP_CONTENT or (tag == "script" and names & {"src", "href", "xlink:href"}):
            self.omitted.append(tag)
            return
        if self.omitted or tag not in _ELEMENTS:
            return
        self.parts.append("<" + tag)
        if tag in ("script", "style"):
            self.raw = tag
            nonce = self.policy.script_nonce if tag == "script" else self.policy.style_nonce
            self.parts.append(f' nonce="{nonce}"')
        for name, value in attrs:
            if not _NAME.fullmatch(name) or name.startswith("on") or name in {
                "nonce", "action", "formaction", "srcset", "xlink:href", "ping", "form", "target",
            }:
                continue
            if name == "href" and not (tag == "a" and value and value.startswith("#")):
                continue
            if name == "src" and not (tag == "img" and value and _IMAGE_DATA.fullmatch(value)):
                continue
            suffix = "" if value is None else f'="{html_lib.escape(value, quote=True)}"'
            self.parts.append(f" {name}{suffix}")
        self.parts.append(">")

    def handle_endtag(self, tag: str) -> None:
        if self.omitted:
            if self.omitted[-1] == tag:
                self.omitted.pop()
        elif tag in _ELEMENTS and tag not in _VOID:
            self.parts.append(f"</{tag}>")
            if tag == self.raw:
                self.raw = None

    def handle_data(self, data: str) -> None:
        if self.omitted:
            return
        if self.raw:
            if self.raw == "script" and "<!--" in data:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "Unsupported legacy script markup")
            self.parts.append(data)
        else:
            self.parts.append(html_lib.escape(data, quote=False))


class _HtmlTableExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: str | None = None
        self.rows: list[list[str]] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._in_cell = False
        self._cell_is_header = False
        self._cell_unavailable = False
        self._cell_parts: list[str] = []
        self._current_row: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low == "title":
            self._in_title = True
            self._title_parts = []
        elif low == "tr" and len(self.rows) < 64:
            self._current_row = []
        elif low in ("th", "td") and self._current_row is not None and len(self._current_row) < 16:
            self._in_cell = True
            self._cell_is_header = low == "th"
            attr_map = {k.strip().lower(): (v or "").strip().lower() for k, v in attrs}
            self._cell_unavailable = (
                not self._cell_is_header
                and (
                    attr_map.get("data-missing") in {"true", "1", "yes"}
                    or attr_map.get("data-state") in {"unavailable", "missing", "absent"}
                )
            )
            self._cell_parts = []

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "title" and self._in_title:
            self._in_title = False
            joined = " ".join("".join(self._title_parts).split())
            if joined and self.title is None:
                self.title = joined
        elif low in ("th", "td") and self._in_cell:
            self._in_cell = False
            if self._current_row is not None:
                if self._cell_unavailable:
                    self._current_row.append("Unavailable")
                else:
                    self._current_row.append(
                        format_fallback_cell("".join(self._cell_parts), is_header=self._cell_is_header)
                    )
        elif low == "tr" and self._current_row is not None:
            if any(cell for cell in self._current_row):
                self.rows.append(self._current_row)
            self._current_row = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_cell:
            self._cell_parts.append(data)


def extract_html_title_and_tables(html_text: str) -> tuple[str | None, list[list[str]]]:
    """Safely extract `<title>` and bounded table rows from a standard `ui://` HTML document."""
    _check_document(html_text)
    parser = _HtmlTableExtractor()
    parser.feed(html_text)
    parser.close()
    return parser.title, parser.rows


def wrap_app_html_with_csp(
    html_text: str,
    csp: McpAppCspPolicy,
    *,
    uri: UiResourceUri,
    binding: PinnedObjectBinding,
) -> str:
    """Wrap standard `text/html;profile=mcp-app` HTML under the host's authoritative nonce CSP."""
    _check_document(html_text)
    document = _Document(csp)
    document.feed(html_text)
    document.close()
    header = csp.header_value()
    escaped_csp = html_lib.escape(header, quote=False).replace('"', "&quot;")
    injected_meta = (
        f'\n<meta http-equiv="Content-Security-Policy" content="{escaped_csp}">\n'
        f'<meta name="synth-app-uri" content="{html_lib.escape(uri.raw, quote=True)}">\n'
        f'<meta name="synth-binding-object-id" content="{html_lib.escape(binding.object_id, quote=True)}">\n'
        f'<meta name="synth-binding-digest" content="{html_lib.escape(binding.content_digest_sha256, quote=True)}">\n'
        '<meta name="synth-wake" content="false">\n'
    )
    cleaned = "".join(document.parts)
    return (
        f'<!DOCTYPE html><html><head><meta charset="utf-8">{injected_meta}</head>'
        f"<body>{cleaned}</body></html>"
    )
