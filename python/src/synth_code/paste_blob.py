"""Large pastes become a ``[Pasted N lines]`` placeholder backed by an input blob (SYN-6453).

A bracketed paste is buffered whole (``PasteBuffer``) and decided once when it ends. Small
pastes go into the draft as text. Larger ones are split at line breaks into chunks of at
most ``paste_blob_bytes_max`` (one ``put_input_blob`` upload each, SYN-6455) and the draft
holds one self-contained token naming every chunk's digest and size, so saved views, the
outbox and retries carry it like any other draft text. On send, ``message_parts`` turns
each token into consecutive blob parts. The daemon (``src/input_queue.rs::resolve_parts``)
joins all parts with one newline, which is exactly the line break each split consumed, so
the model receives the pasted text byte for byte.

Only the composer and the external editor ever see the token's encoding; every other
surface (transcript echo, history, failed and typed-ahead rows) shows ``readable_draft``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from .blobs import read_blob
from .client import Rejected
from .fault_words import failed_line, why
from .limits import LIMITS

__all__ = [
    "BlobPart",
    "DraftBlobs",
    "InlinePaste",
    "PasteBuffer",
    "PasteCapture",
    "PasteRefusal",
    "PasteRefusalCode",
    "PasteToken",
    "PastedTextUnreadable",
    "display_draft",
    "expand_draft",
    "long_message_parts",
    "message_parts",
    "paste_token_text",
    "paste_tokens",
    "pending_draft_status",
    "plan_paste",
    "readable_draft",
    "recall_draft",
    "split_at_lines",
    "upload_blob",
]

PASTE_INLINE_BYTES_MAX = LIMITS.paste_inline_bytes_max
PASTE_BYTES_MAX = LIMITS.paste_bytes_max
PASTE_PLACEHOLDERS_MAX = LIMITS.paste_placeholders_max
PASTE_BLOB_BYTES_MAX = LIMITS.paste_blob_bytes_max
PASTE_MESSAGE_BLOB_BYTES_MAX = LIMITS.paste_message_blob_bytes_max
PASTE_MESSAGE_PARTS_MAX = LIMITS.paste_message_parts_max

# The draft token. The digest and size make it self-contained; the composer shows only the
# label (``display_draft``), and editing treats the whole token as one character. One token
# names one or more blobs (``sha:bytes`` joined by commas), in paste order.
_BLOB_REF = r"[0-9a-f]{64}:\d+"
_TOKEN = re.compile(rf"\[Pasted (\d+) lines? · blob ({_BLOB_REF}(?:,{_BLOB_REF})*)\]")


@dataclass(frozen=True, slots=True)
class BlobPart:
    """A stored input blob, as ``put_input_blob`` returns it and ``submit_input`` takes it."""

    sha256: str
    bytes: int

    def wire(self) -> dict:
        return {"type": "blob", "sha256": self.sha256, "bytes": self.bytes}


@dataclass(frozen=True, slots=True)
class PasteToken:
    start: int
    end: int
    lines: int
    blobs: tuple[BlobPart, ...]

    @property
    def label(self) -> str:
        return f"[Pasted {self.lines} line{'' if self.lines == 1 else 's'}]"


def paste_token_text(lines: int, blobs: tuple[BlobPart, ...]) -> str:
    noun = "line" if lines == 1 else "lines"
    refs = ",".join(f"{blob.sha256}:{blob.bytes}" for blob in blobs)
    return f"[Pasted {lines} {noun} · blob {refs}]"


def _blob_refs(refs: str) -> tuple[BlobPart, ...]:
    return tuple(BlobPart(sha, int(size)) for sha, size in (ref.split(":") for ref in refs.split(",")))


def paste_tokens(draft: str) -> list[PasteToken]:
    return [
        PasteToken(m.start(), m.end(), int(m[1]), _blob_refs(m[2])) for m in _TOKEN.finditer(draft)
    ]


def readable_draft(text: str) -> str:
    """``text`` with every paste token shown as its ``[Pasted N lines]`` label."""
    return _TOKEN.sub(lambda m: PasteToken(0, 0, int(m[1]), ()).label, text)


def pending_draft_status(error: object) -> str:
    """The composer status for a draft kept after ``error``, paste tokens shown as labels."""
    return readable_draft(failed_line("Pending draft", error if isinstance(error, BaseException) else str(error)))


def split_at_lines(text: str, chunk_max: int) -> list[str] | None:
    """Split ``text`` at line breaks into chunks of at most ``chunk_max`` bytes, or ``None``.

    Each split consumes exactly one ``\n``, so ``"\n".join(chunks) == text``. A trailing
    newline stays glued to the last line, and every unit is at most ``chunk_max - 1`` bytes,
    so no chunk is ever empty (the daemon refuses an empty upload). ``None``: a single line is
    too long to split at a line break.
    """
    units = text.split("\n")
    if len(units) > 1 and units[-1] == "":
        units.pop()
        units[-1] += "\n"
    if any(len(unit.encode()) >= chunk_max for unit in units):
        return None
    chunks = [units[0]]
    for unit in units[1:]:
        if len(chunks[-1].encode()) + 1 + len(unit.encode()) <= chunk_max:
            chunks[-1] += "\n" + unit
        else:
            chunks.append(unit)
    return chunks


class PasteRefusalCode(StrEnum):
    """Why a paste was refused. Closed: add a member before refusing anew."""

    TOO_LARGE = "paste_too_large"
    LINE_TOO_LONG = "paste_line_too_long"
    PLACEHOLDER_LIMIT = "paste_placeholder_limit"
    MESSAGE_PARTS_LIMIT = "paste_message_parts_limit"
    MESSAGE_BLOB_BYTES_LIMIT = "paste_message_blob_bytes_limit"
    FOREIGN_BLOB = "paste_foreign_blob"
    UPLOAD_FAILED = "paste_upload_failed"


@dataclass(frozen=True, slots=True)
class PasteRefusal:
    """Typed refusal: nothing was inserted and the draft is unchanged."""

    code: PasteRefusalCode
    actual: int
    limit: int
    detail: str = ""

    @property
    def message(self) -> str:
        if self.code is PasteRefusalCode.TOO_LARGE:
            return f"Paste refused · {self.actual} bytes is over the {self.limit}-byte paste limit"
        if self.code is PasteRefusalCode.LINE_TOO_LONG:
            return f"Paste refused · one line is over the {self.limit}-byte upload limit"
        if self.code is PasteRefusalCode.PLACEHOLDER_LIMIT:
            return f"Paste refused · a message holds at most {self.limit} pasted blocks"
        if self.code is PasteRefusalCode.MESSAGE_PARTS_LIMIT:
            return f"Paste refused · the message would need {self.actual} parts, over {self.limit}"
        if self.code is PasteRefusalCode.MESSAGE_BLOB_BYTES_LIMIT:
            return f"Paste refused · the message would carry {self.actual} pasted bytes, over {self.limit}"
        if self.code is PasteRefusalCode.FOREIGN_BLOB:
            return f"Pasted text belongs to an earlier run and is gone ({self.detail})"
        return f"Paste refused · could not store the pasted text ({self.detail})"


@dataclass(frozen=True, slots=True)
class PasteCapture:
    """One finished bracketed paste. ``overflow`` means bytes past the hard max were dropped."""

    text: str
    size: int
    overflow: bool


class PasteBuffer:
    """Collect one bracketed paste's characters; bounded at one byte past ``PASTE_BYTES_MAX``."""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._size = 0

    def feed(self, text: str) -> None:
        self._size += len(text.encode())
        if self._size <= PASTE_BYTES_MAX:
            self._parts.append(text)

    def take(self) -> PasteCapture:
        return PasteCapture("".join(self._parts), self._size, self._size > PASTE_BYTES_MAX)


def upload_blob(client, text: str) -> BlobPart | PasteRefusal:
    """Store ``text`` with ``put_input_blob``; a refused or dropped call is a typed refusal."""
    size = len(text.encode())
    try:
        reply = client.send("put_input_blob", text=text)
    except (Rejected, OSError) as error:
        return PasteRefusal(PasteRefusalCode.UPLOAD_FAILED, size, PASTE_BLOB_BYTES_MAX, str(error))
    if reply.get("type") != "blob" or reply.get("bytes") != size:
        return PasteRefusal(
            PasteRefusalCode.UPLOAD_FAILED, size, PASTE_BLOB_BYTES_MAX, "blob reference disagrees"
        )
    return BlobPart(reply["sha256"], size)


@dataclass(frozen=True, slots=True)
class InlinePaste:
    """Small enough: insert the text itself."""

    text: str


def plan_paste(
    draft: str, text: str, size: int, *, overflow: bool, fits_inline: bool,
    upload: Callable[[str], BlobPart | PasteRefusal],
) -> InlinePaste | PasteRefusal:
    """Decide one finished paste: inline text, a placeholder token, or a typed refusal.

    ``fits_inline`` says whether the composer could take ``text`` itself.
    """
    if overflow or size > PASTE_BYTES_MAX:
        return PasteRefusal(PasteRefusalCode.TOO_LARGE, size, PASTE_BYTES_MAX)
    if size <= PASTE_INLINE_BYTES_MAX and fits_inline:
        return InlinePaste(text)
    held = paste_tokens(draft)
    if len(held) >= PASTE_PLACEHOLDERS_MAX:
        return PasteRefusal(PasteRefusalCode.PLACEHOLDER_LIMIT, len(held) + 1, PASTE_PLACEHOLDERS_MAX)
    chunks = split_at_lines(text, PASTE_BLOB_BYTES_MAX)
    if chunks is None:
        return PasteRefusal(PasteRefusalCode.LINE_TOO_LONG, size, PASTE_BLOB_BYTES_MAX)
    blobs = [blob for token in held for blob in token.blobs]
    # Worst case: every token is followed by a text part, plus one leading text part.
    parts = len(blobs) + len(chunks) + len(held) + 2
    if parts > PASTE_MESSAGE_PARTS_MAX:
        return PasteRefusal(PasteRefusalCode.MESSAGE_PARTS_LIMIT, parts, PASTE_MESSAGE_PARTS_MAX)
    blob_bytes = sum(blob.bytes for blob in blobs) + size
    if blob_bytes > PASTE_MESSAGE_BLOB_BYTES_MAX:
        return PasteRefusal(
            PasteRefusalCode.MESSAGE_BLOB_BYTES_LIMIT, blob_bytes, PASTE_MESSAGE_BLOB_BYTES_MAX
        )
    stored: list[BlobPart] = []
    for chunk in chunks:
        blob = upload(chunk)
        if isinstance(blob, PasteRefusal):
            return blob
        stored.append(blob)
    lines = text.count("\n") + (0 if text.endswith("\n") else 1)
    return InlinePaste(paste_token_text(lines, tuple(stored)))


def long_message_parts(text: str, upload: Callable[[str], BlobPart | PasteRefusal]) -> list[dict]:
    """``submit_input`` parts for TEXT of any size a client may send, or ``ValueError`` in a person's words.

    Text the input queue takes inline stays inline. A longer one begins inline, so the transcript shows the
    person's own first words, and its rest is stored; the daemon joins the parts with the newline each split used.
    """
    if not text.strip():
        raise ValueError("Empty message")
    if len(text.encode()) <= PASTE_BLOB_BYTES_MAX:
        return [{"type": "text", "text": text}]
    chunks = split_at_lines(text, PASTE_BLOB_BYTES_MAX)
    if chunks is None:
        raise ValueError(f"One line is longer than {PASTE_BLOB_BYTES_MAX} bytes.")
    if len(chunks) > PASTE_MESSAGE_PARTS_MAX or len(text.encode()) > PASTE_MESSAGE_BLOB_BYTES_MAX:
        raise ValueError(f"Message is {len(text.encode())} UTF-8 bytes. Maximum is {PASTE_MESSAGE_BLOB_BYTES_MAX}.")
    inline, stored = ([chunks[0]], chunks[1:]) if chunks[0].strip() else ([], chunks)
    parts = [{"type": "text", "text": chunk} for chunk in inline]
    for chunk in stored:
        blob = upload(chunk)
        if isinstance(blob, PasteRefusal):
            raise ValueError(f"Message not stored · {blob.detail or blob.code}")
        parts.append(blob.wire())
    return parts


def message_parts(text: str) -> list[dict]:
    """Split a draft into ``submit_input`` parts; whitespace-only text between blobs is dropped."""
    parts: list[dict] = []
    cursor = 0
    for token in paste_tokens(text):
        if text[cursor:token.start].strip():
            parts.append({"type": "text", "text": text[cursor:token.start]})
        parts.extend(blob.wire() for blob in token.blobs)
        cursor = token.end
    if text[cursor:].strip() or not parts:
        parts.append({"type": "text", "text": text[cursor:]})
    return parts


def display_draft(draft: str, caret: int) -> tuple[str, int]:
    """The composer's view of ``draft``: each token shown as its label, caret mapped."""
    shown: list[str] = []
    cursor = shift = 0
    mapped = caret
    for token in paste_tokens(draft):
        shown += [draft[cursor:token.start], token.label]
        if token.start < caret < token.end:
            mapped = token.start + shift + len(token.label)
        shift += len(token.label) - (token.end - token.start)
        if caret >= token.end:
            mapped = caret + shift
        cursor = token.end
    shown.append(draft[cursor:])
    return "".join(shown), mapped


def expand_draft(draft: str, read: Callable[[BlobPart], str]) -> str:
    """Replace every token with its blob's text, for the external editor."""
    out, cursor = [], 0
    for token in paste_tokens(draft):
        out.append(draft[cursor:token.start])
        out.append("\n".join(read(blob) for blob in token.blobs))
        cursor = token.end
    out.append(draft[cursor:])
    return "".join(out)


def recall_draft(parts: Sequence[Mapping], read: Callable[[BlobPart], str]) -> str:
    """Rebuild the composer draft a sent message came from (``message_parts`` inverted).

    Text parts come back as written; each run of consecutive blob parts becomes one paste
    token, its line count taken from the blobs' text. ``read`` raises when a blob is gone.
    Sending the result gives the same parts again, so a recalled paste is never reduced to
    its ``[Text attachment: N bytes]`` marker.
    """
    out: list[str] = []
    run: list[BlobPart] = []

    def close() -> None:
        if run:
            text = "\n".join(read(blob) for blob in run)
            lines = text.count("\n") + (0 if text.endswith("\n") else 1)
            out.append(paste_token_text(lines, tuple(run)))
            run.clear()

    for part in parts:
        if part["type"] == "blob":
            run.append(BlobPart(part["sha256"], part["bytes"]))
            continue
        close()
        out.append(part["text"])
    close()
    return "".join(out)


class PastedTextUnreadable(ValueError):
    """Typed: a paste token's blob could not be read back (missing, refused or corrupt)."""


class DraftBlobs:
    """Expand and re-collapse paste tokens for the external editor (Ctrl+G)."""

    def __init__(self, client) -> None:
        self._client = client

    def expand(self, draft: str) -> str:
        return expand_draft(draft, self._read)

    def recall(self, parts: Sequence[Mapping]) -> str | PasteRefusal:
        """The draft a journal input was sent from, or ``FOREIGN_BLOB`` when a blob is gone."""
        try:
            return recall_draft(parts, self._read)
        except PastedTextUnreadable as error:
            return PasteRefusal(PasteRefusalCode.FOREIGN_BLOB, 0, PASTE_BLOB_BYTES_MAX, str(error))

    def _read(self, blob: BlobPart) -> str:
        try:
            return read_blob(self._client, {"sha256": blob.sha256, "bytes": blob.bytes}).decode()
        except (Rejected, OSError, ValueError) as error:
            raise PastedTextUnreadable(f"Pasted text could not be read · {error}") from error

    def foreign(self, draft: str) -> PasteRefusal | None:
        """A typed refusal when a token names a blob this run does not hold.

        Prompt history keeps the token, not the pasted text (the history file stays small
        and holds no paste bodies), so a recall from an earlier run cannot re-upload: it is
        refused visibly instead of sending a draft the daemon would reject.
        """
        for token in paste_tokens(draft):
            for blob in token.blobs:
                try:
                    read_blob(self._client, {"sha256": blob.sha256, "bytes": blob.bytes})
                except (Rejected, OSError, ValueError) as error:
                    return PasteRefusal(
                        PasteRefusalCode.FOREIGN_BLOB, blob.bytes, PASTE_BLOB_BYTES_MAX,
                        f"{token.label} · {why(error)}",
                    )
        return None

    def collapse(self, text: str, inline_max: int) -> str | PasteRefusal:
        """Text the composer can hold stays text; larger text becomes one paste token."""
        size = len(text.encode())
        if size <= inline_max:
            return text
        planned = plan_paste(
            "", text, size, overflow=False, fits_inline=False,
            upload=lambda body: upload_blob(self._client, body),
        )
        return planned if isinstance(planned, PasteRefusal) else planned.text
