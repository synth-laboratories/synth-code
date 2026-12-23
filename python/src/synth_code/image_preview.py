"""Show a bounded preview of a local image before sending it."""

from __future__ import annotations

import stat
import struct
import subprocess
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from .image_input import MAX_IMAGE_BYTES, ImageToken, image_token, is_slash_command
from .limits import LIMITS

__all__ = ["IMAGE_LABEL", "PreviewWorker", "draft_image_span", "preview_draft"]

IMAGE_LABEL = "[Image #1]"
PREVIEW_WIDTH = LIMITS.image_preview_width_cells
PREVIEW_HEIGHT = LIMITS.image_preview_height_cells
SIPS = Path("/usr/bin/sips")


def _draft_image(draft: str) -> ImageToken | None:
    return None if is_slash_command(draft) else image_token(draft)


def draft_image_span(draft: str) -> tuple[int, int] | None:
    token = _draft_image(draft)
    return (token.start, token.end) if token else None


def preview_draft(
    draft: str, caret: int, state: Path, rows: int, *, worker=None
) -> tuple[str, int, tuple[tuple[int, ...], ...]]:
    token = _draft_image(draft)
    if token is None:
        return draft, caret, ()
    source, start, end = token.path, token.start, token.end
    spacer = " " if draft[end:] and not draft[end].isspace() else ""
    label = IMAGE_LABEL + spacer
    if caret > end:
        caret += len(label) - (end - start)
    elif caret > start:
        caret = start + len(label)
    display = draft[:start] + label + draft[end:]
    return display, caret, _preview(source, state, worker)[:rows] if rows else ()


class PreviewWorker:
    """Keep one raster conversion in flight per terminal, even across draft edits."""

    def __init__(self, submit):
        self.submit = submit
        self.key = None
        self.future = None

    def read(self, key):
        if self.future is not None:
            if not self.future.done():
                return ()
            if self.key == key:
                return self.future.result()
        self.key = key
        self.future = self.submit(_raster, *key)
        return ()


def _preview(source: Path, state: Path, worker) -> tuple[tuple[int, ...], ...]:
    if not SIPS.is_file():
        return ()
    try:
        info = source.stat()
    except OSError:
        return ()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_IMAGE_BYTES:
        return ()
    key = (source.absolute(), state, info.st_mtime_ns, info.st_size)
    return worker.read(key) if worker is not None else _raster(*key)


def _raster(
    source: Path, state: Path, modified: int, size: int
) -> tuple[tuple[int, ...], ...]:
    """A failed conversion shows no preview and is retried on the next read."""
    try:
        return _converted(source, state, modified, size)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ()


# lru_cache never stores a raised call, so only successful conversions are cached.
@lru_cache(maxsize=16)
def _converted(
    source: Path, state: Path, modified: int, size: int
) -> tuple[tuple[int, ...], ...]:
    with TemporaryDirectory(dir=state) as directory:
        bitmap = Path(directory) / "thumbnail.bmp"
        subprocess.run(
            [SIPS, "-Z", "48", "-s", "format", "bmp", source, "--out", bitmap],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=LIMITS.image_preview_render_timeout_seconds,
            check=True,
        )
        return _cells(bitmap.read_bytes())


def _cells(bitmap: bytes) -> tuple[tuple[int, ...], ...]:
    if len(bitmap) < 54 or bitmap[:2] != b"BM":
        raise ValueError("Invalid thumbnail bitmap")
    offset = struct.unpack_from("<I", bitmap, 10)[0]
    width, height, _, bits, compression = struct.unpack_from("<iiHHI", bitmap, 18)
    if not (0 < width <= 48 and 0 < abs(height) <= 48 and bits in (24, 32)):
        raise ValueError("Invalid thumbnail dimensions or depth")
    if compression not in (0, 3):
        raise ValueError("Unsupported thumbnail encoding")
    bytes_per_pixel = bits // 8
    stride = (width * bytes_per_pixel + 3) & ~3
    if offset < 54 or offset + abs(height) * stride > len(bitmap):
        raise ValueError("Truncated thumbnail bitmap")
    columns = min(PREVIEW_WIDTH, width)
    rows = max(1, min(PREVIEW_HEIGHT, round(abs(height) * columns / (2 * width))))
    preview = []
    for row in range(rows):
        y = min(abs(height) - 1, (2 * row + 1) * abs(height) // (2 * rows))
        if height > 0:
            y = height - 1 - y
        cells = []
        for col in range(columns):
            x = min(width - 1, (2 * col + 1) * width // (2 * columns))
            position = offset + y * stride + x * bytes_per_pixel
            blue, green, red = bitmap[position : position + 3]
            cells.append((21 * red + 72 * green + 7 * blue) * 23 // 25500)
        preview.append(tuple(cells))
    return tuple(preview)
