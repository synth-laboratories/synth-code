"""The pinned PDF library wheel the macOS app carries, and the check of its bytes."""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from importlib.resources import files
from pathlib import Path

from .limits import LIMITS

__all__ = ("PDF_WHEEL", "PdfWheelPin", "PdfWheelRefusal", "PdfWheelRefused")

_MAX_WHEEL_BYTES = LIMITS.pdf_wheel_bytes_max


class PdfWheelRefusal(StrEnum):
    LOCK_INVALID = "pdf_wheel_lock_invalid"
    MISSING = "pdf_wheel_missing"
    LINKED = "pdf_wheel_linked"
    CHANGED = "pdf_wheel_changed"


class PdfWheelRefused(ValueError):
    """The PDF wheel cannot be used: code and cause."""

    def __init__(self, code: PdfWheelRefusal, cause: str) -> None:
        self.code, self.cause = code, cause
        super().__init__(f"{code}: {cause}")


@dataclass(frozen=True, slots=True)
class PdfWheelPin:
    version: str
    filename: str
    sha256: str

    @classmethod
    def decode(cls, text: str) -> PdfWheelPin:
        """Read the one package and one wheel of ``schema/pdf_wheel.lock``."""
        try:
            (package,) = tomllib.loads(text)["package"]
            (wheel,) = package["wheels"]
            algorithm, _, digest = wheel["hash"].partition(":")
            pin = cls(package["version"], wheel["path"], digest)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise PdfWheelRefused(PdfWheelRefusal.LOCK_INVALID, repr(error)) from error
        if algorithm != "sha256" or len(digest) != 64:
            raise PdfWheelRefused(PdfWheelRefusal.LOCK_INVALID, f"hash: {wheel['hash']}")
        return pin

    def require(self, path: Path) -> Path:
        """Return ``path`` once its bytes are the pinned wheel's."""
        if path.is_symlink():
            raise PdfWheelRefused(PdfWheelRefusal.LINKED, str(path))
        if not path.is_file():
            raise PdfWheelRefused(PdfWheelRefusal.MISSING, f"{path} (sha256 {self.sha256})")
        size = path.stat().st_size
        if size > _MAX_WHEEL_BYTES:
            raise PdfWheelRefused(PdfWheelRefusal.CHANGED, f"{path} is {size} bytes")
        found = hashlib.sha256(path.read_bytes()).hexdigest()
        if found != self.sha256:
            raise PdfWheelRefused(
                PdfWheelRefusal.CHANGED, f"{path} has sha256 {found}, expected {self.sha256}"
            )
        return path


PDF_WHEEL = PdfWheelPin.decode(
    files("synth_code").joinpath("schema/pdf_wheel.lock").read_text(encoding="utf-8")
)
