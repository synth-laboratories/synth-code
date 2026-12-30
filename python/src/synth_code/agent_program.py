"""The program of an outside agent: its maker's own release for Linux, by version and sha256 (SUB-1537).

`schema/agent_programs.json` names each file. Only the person's yes downloads one, and only that file is ever used: it
is checked when it arrives, before each start, and once more in the box before it runs. We build and change nothing.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import BinaryIO, Final

from .egress_http import CHUNK
from .limits import LIMITS
from .owner_file import directory

__all__ = ("AgentProgram", "ProgramRefused", "program")

_SCHEMA: Final = "synth.agent-programs.v1"
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_MACHINES: Final = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}


class ProgramRefused(ValueError):
    """The program is not here, or not the one that was named. Nothing of it runs."""


@dataclass(frozen=True, slots=True)
class AgentProgram:
    id: str
    version: str
    maker: str
    source: str
    take: tuple[str, ...]  # what the box unpacks of it
    url: str
    sha256: str
    bytes: int
    in_image: bool = False  # carried by the pinned box image rather than streamed as an archive

    def __post_init__(self) -> None:
        if self.in_image:
            if self.url or self.sha256 or self.bytes != 0 or self.take:
                raise ProgramRefused("an in-image program is carried by the box image, not a separate archive")
            return
        if not _SHA256.fullmatch(self.sha256) or not self.url.startswith("https://") or self.bytes < 1:
            raise ProgramRefused("a program is named by its https address, its sha256 and its size")

    @classmethod
    def installed(cls, id: str, version: str, maker: str, source: str) -> AgentProgram:
        """A program installed inside the pinned box image (verified by the image's sha256 digest)."""
        return cls(id, version, maker, source, (), "", "", 0, in_image=True)

    @property
    def line(self) -> str:
        if self.in_image:
            return f"Program · {self.id} {self.version} by {self.maker} · {self.source} · installed in box image"
        return f"Program · {self.id} {self.version} by {self.maker} · {self.source} · {self.megabytes} MB · sha256 {self.sha256}"

    @property
    def megabytes(self) -> int:
        return round(self.bytes / 1_000_000)

    def place(self, folder: Path) -> Path:
        return folder / self.sha256

    def here(self, folder: Path) -> bool:
        return True if self.in_image else self.place(folder).is_file()

    @contextmanager
    def checked(self, folder: Path) -> Iterator[BinaryIO]:
        """The file, read through and found to be the one. Raises ProgramRefused."""
        if self.in_image:
            raise ProgramRefused(f"{self.id} {self.version} lives in the box image, not as an archive")
        try:
            descriptor = os.open(self.place(folder), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as error:
            raise ProgramRefused(f"{self.id} {self.version} is not on this computer") from error
        with os.fdopen(descriptor, "rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != self.sha256:
                raise ProgramRefused(f"The file of {self.id} {self.version} is not the one that was named. Download it again")
            file.seek(0)
            yield file

    def download(self, folder: Path, fetch: Callable[[str], BinaryIO] | None = None) -> None:
        """Fetch exactly this file. Raises ProgramRefused; nothing stays then."""
        if self.in_image:
            raise ProgramRefused(f"{self.id} {self.version} lives in the box image and is not downloaded separately")
        directory(folder)
        part = folder / f"{self.sha256}.part"
        digest, left = hashlib.sha256(), self.bytes
        try:
            with (fetch or _fetch)(self.url) as far, open(part, "wb", opener=_own) as near:
                while block := far.read(min(CHUNK, left + 1)):
                    left -= len(block)
                    if left < 0:
                        break
                    digest.update(block)
                    near.write(block)
                near.flush()
                os.fsync(near.fileno())
            if left or digest.hexdigest() != self.sha256:
                raise ProgramRefused(f"Not kept · what came is not {self.id} {self.version} as it was named")
            part.replace(self.place(folder))
        except (OSError, http.client.HTTPException) as error:
            raise ProgramRefused(f"Not downloaded · {type(error).__name__}") from error
        finally:
            part.unlink(missing_ok=True)


def _own(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Keep redirects on the original origin, including catalogued GitHub release mirrors."""

    def __init__(self, source: str | None = None) -> None:
        super().__init__()
        self.release_hosts: frozenset[str] = frozenset()
        if (
            source is not None
            and source.startswith("https://github.com/")
            and "/releases/download/" in source
            and any(item["url"] == source for entry in _programs() for item in entry["files"].values())
        ):
            self.release_hosts = frozenset({
                "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
            })

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin = urllib.parse.urlsplit(req.full_url)
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        target = urllib.parse.urlsplit(resolved)
        if target.scheme != "https":
            raise ProgramRefused("Not downloaded · it leads to an address without https")
        if self.release_hosts:
            allowed = target.hostname in self.release_hosts and target.netloc.lower() in (
                target.hostname, f"{target.hostname}:443",
            )
        else:
            allowed = bool(target.hostname) and target.hostname == origin.hostname and (
                target.port or 443
            ) == (origin.port or 443)
        if not allowed:
            raise ProgramRefused("Not downloaded · it redirects to a different host")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _fetch(url: str) -> BinaryIO:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ProgramRefused("Not downloaded · it leads to an address without https")
    asked = urllib.request.Request(url, headers={"User-Agent": "synth-code"})
    return urllib.request.build_opener(_HttpsOnly(url)).open(asked, timeout=LIMITS.agent_program_stalled_seconds)


def _programs() -> list[dict]:
    document = json.loads(files("synth_code").joinpath("schema/agent_programs.json").read_text("utf-8"))
    if document["schema"] != _SCHEMA:
        raise ProgramRefused(f"agent_programs_schema: {document['schema']}")
    return document["programs"]


def program(name: str, machine: str | None = None) -> AgentProgram:
    """The file for a box on this computer. Raises ProgramRefused."""
    raw = next((raw for raw in _programs() if raw["id"] == name), None)
    file = None if raw is None else raw["files"].get(_MACHINES.get(machine or platform.machine(), ""))
    if file is None:
        raise ProgramRefused(f"There is no {name} for boxes on this computer")
    return AgentProgram(raw["id"], raw["version"], raw["maker"], raw["source"], tuple(raw["take"]), **file)
