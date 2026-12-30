"""Attach a local image to a Core turn without putting its bytes in the journal."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from .limits import LIMITS

STATE_ENV = "SYNTH_CODE_PANEL_STATE"

__all__ = ["STATE_ENV", "ImageToken", "image_draft", "image_token", "is_slash_command", "retain_image", "turn_image"]

MAX_IMAGE_BYTES = LIMITS.image_attachment_bytes_max
IMAGE_FORMATS = (".jpeg", ".jpg", ".png", ".webp")
# One path token: either quoted, or unquoted with only backslash-escaped whitespace.
IMAGE_PATH = re.compile(
    r"""(?<!\S)(?:"""
    r"""(?P<quote>['"])(?P<quoted>(?:/|~/|\./)[^'"\r\n]*?\.(?:jpe?g|png|webp))(?P=quote)"""
    r"""|(?P<bare>(?:/|~/|\./)(?:\\[^\r\n]|[^\s\\'"])*?\.(?:jpe?g|png|webp))(?!/)"""
    r""")""",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ImageToken:
    path: Path
    start: int
    end: int


def image_token(text: str) -> ImageToken | None:
    """The first path token that names an existing image file; prose never counts."""
    for match in IMAGE_PATH.finditer(text):
        raw = match["quoted"] or re.sub(r"\\(.)", r"\1", match["bare"])
        path = Path(raw).expanduser()
        if path.is_file():
            return ImageToken(path, *match.span())
    return None


def image_draft(text: str) -> tuple[Path, str] | None:
    token = image_token(text)
    if token is None:
        return None
    caption = " ".join(
        part
        for part in (text[: token.start].rstrip(), text[token.end :].lstrip())
        if part
    )
    return token.path, caption


def is_slash_command(text: str) -> bool:
    if not text.startswith("/"):
        return False
    head = text.split(maxsplit=1)[0]
    return "/" not in head[1:] and IMAGE_PATH.match(head) is None


def _image_key(run: str, turn: str) -> str:
    return hashlib.sha256(f"{run}\0{turn}".encode()).hexdigest()


def _image_bytes(source: Path) -> bytes:
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("Image attachment must be a regular file")
        data = handle.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image attachment exceeds 10 MiB")
    signatures = {
        ".png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": data.startswith(b"\xff\xd8\xff"),
        ".jpeg": data.startswith(b"\xff\xd8\xff"),
        ".webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }
    if not signatures[source.suffix.lower()]:
        raise ValueError("Image contents do not match the file extension")
    return data


def retain_image(state: Path, run: str, turn: str, source: Path) -> None:
    try:
        data = _image_bytes(source)
    except OSError as error:
        raise ValueError(
            f"Cannot read image {source.name}: {error.strerror}"
        ) from error
    directory = state / "attachments"
    directory.mkdir(mode=0o700, exist_ok=True)
    key = _image_key(run, turn)
    target = directory / (key + source.suffix.lower())
    with NamedTemporaryFile(dir=directory) as staging:
        staging.write(data)
        staging.flush()
        try:
            os.link(staging.name, target)
        except FileExistsError:
            if _image_bytes(target) != data:
                raise ValueError(
                    "This pending message already has a different image"
                ) from None


def turn_image(request: dict) -> Path | None:
    state = os.environ.get(STATE_ENV)
    if not state or request.get("role") != "core":
        return None
    identity = request["identity"].rsplit("/", 3)
    if len(identity) != 4 or identity[1] != "core":
        return None
    run, _, turn, _ = identity
    directory = Path(state) / "attachments"
    key = _image_key(run, turn)
    return next(
        (
            path
            for suffix in IMAGE_FORMATS
            if (path := directory / (key + suffix)).is_file()
        ),
        None,
    )
