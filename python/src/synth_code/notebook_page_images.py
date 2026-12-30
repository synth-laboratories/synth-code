"""An image of the project for a page: the bytes of a PNG or JPEG file, or why it is not drawn.

Only the picture formats that hold no program are read. The path is resolved by the reader of all project files, which
follows no link out of the project and opens no credential file.
"""

from __future__ import annotations

import base64
import struct
from typing import Any, Final

from .limits import LIMITS
from .notebook_page_blocks import ImageRefusal, refused_path
from .notebook_policy import PolicyError, Refusal, _read_input
from .notebook_project import NotebookProject

__all__ = ("page_image",)

_PNG: Final = b"\x89PNG\r\n\x1a\n"
_PNG_HEAD: Final = b"IHDR"
_PNG_HEAD_AT: Final = len(_PNG) + struct.calcsize(">I")  # The size of the chunk comes first.
_PNG_SIZE: Final = struct.Struct(">II")
_JPEG: Final = b"\xff\xd8\xff"
# Start-of-frame marks. The others between C0 and CF hold tables.
_FRAMES: Final = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_ALONE: Final = frozenset({0x01, *range(0xD0, 0xD8)})


def _png_size(data: bytes) -> tuple[int, int] | None:
    size_at = _PNG_HEAD_AT + len(_PNG_HEAD)
    if len(data) < size_at + _PNG_SIZE.size or not data.startswith(_PNG_HEAD, _PNG_HEAD_AT):
        return None
    return _PNG_SIZE.unpack_from(data, size_at)


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    at = 2
    while at + 9 <= len(data) and data[at] == 0xFF:
        mark = data[at + 1]
        if mark == 0xFF or mark in _ALONE:
            at += 1 if mark == 0xFF else 2
            continue
        if mark in _FRAMES:
            height, width = struct.unpack_from(">HH", data, at + 5)
            return width, height
        at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
    return None


def _looked_at(data: bytes) -> tuple[str, tuple[int, int]] | ImageRefusal:
    if len(data) > LIMITS.notebook_page_blocks_image_bytes:
        return ImageRefusal.BYTES
    mime, size = "image/png", None
    if data.startswith(_PNG):
        size = _png_size(data)
    elif data.startswith(_JPEG):
        mime, size = "image/jpeg", _jpeg_size(data)
    if size is None or not all(size):
        return ImageRefusal.FORMAT
    if size[0] * size[1] > LIMITS.notebook_page_blocks_image_pixels:
        return ImageRefusal.PIXELS
    return mime, size


def _refused(reason: ImageRefusal) -> dict[str, Any]:
    return {"refusal": reason.value}


def page_image(project: NotebookProject, path: object) -> dict[str, Any]:
    """The image at PATH as a page names it, or its refusal. A refusal is an answer: the page shows its words."""
    if not isinstance(path, str) or not path:
        return _refused(ImageRefusal.UNAVAILABLE)
    if (reason := refused_path(path)) is not None:
        return _refused(reason)
    if any(part.startswith(".") for part in path.split("/")):
        return _refused(ImageRefusal.UNAVAILABLE)
    try:
        data = _read_input(project.root, path)
    except PolicyError as error:
        return _refused(ImageRefusal.BYTES if error.code is Refusal.INPUT_LIMIT else ImageRefusal.UNAVAILABLE)
    looked = _looked_at(data)
    if isinstance(looked, ImageRefusal):
        return _refused(looked)
    mime, (width, height) = looked
    return {
        "refusal": None, "mime": mime, "width": width, "height": height, "base64": base64.b64encode(data).decode("ascii"),
    }
