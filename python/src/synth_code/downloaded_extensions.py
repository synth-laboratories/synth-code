"""Owner-local, immutable cache for pinned Synth release extensions."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Callable
from itertools import islice
from pathlib import Path

from .extension_downloads import DownloadRefused, fetch, validate_name, verify
from .limits import LIMITS

__all__ = ("download", "names", "read")

_CONTENT_BYTES_MAX = LIMITS.mcp_result_bytes_max
_RECEIPT_BYTES_MAX = 6 * _CONTENT_BYTES_MAX + 1024
_ENTRIES_MAX = LIMITS.extension_cache_entries_max


def _root(kind: str, *, create: bool = False) -> Path:
    root = Path.home() / ".synth-code" / f"downloaded-{kind}s"
    if root.is_symlink() or root.parent.is_symlink():
        raise DownloadRefused(
            f"{kind}_cache_invalid",
            "Downloaded extension cache requires real directories",
        )
    if create:
        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise DownloadRefused(
                f"{kind}_cache_unwritable",
                "Cannot create the downloaded extension cache",
            ) from error
    if root.exists():
        info = root.stat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise DownloadRefused(
                f"{kind}_cache_invalid",
                "Downloaded extension cache must be owner-private",
            )
    return root


def _receipt(kind: str, path: Path) -> dict[str, str] | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise DownloadRefused(
            f"{kind}_cache_invalid", f"Cannot open downloaded extension {path.stem}"
        ) from error
    try:
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise DownloadRefused(
                    f"{kind}_cache_invalid",
                    "Downloaded extension must be an owner-private file",
                )
            payload = stream.read(_RECEIPT_BYTES_MAX + 1)
        if len(payload) > _RECEIPT_BYTES_MAX:
            raise DownloadRefused(
                f"{kind}_cache_invalid", "Downloaded extension receipt is too large"
            )
        receipt = json.loads(payload)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise DownloadRefused(
            f"{kind}_cache_invalid", f"Cannot read downloaded extension {path.stem}"
        ) from error
    if not isinstance(receipt, dict) or set(receipt) != {
        "schema",
        "commit",
        "sha256",
        "content",
    }:
        raise DownloadRefused(
            f"{kind}_cache_invalid",
            "Downloaded extension receipt has unexpected fields",
        )
    if receipt["schema"] != f"synth-code.downloaded-{kind}.v1" or not all(
        isinstance(value, str) for value in receipt.values()
    ):
        raise DownloadRefused(
            f"{kind}_cache_invalid", "Downloaded extension receipt has invalid fields"
        )
    try:
        raw = receipt["content"].encode("utf-8")
    except UnicodeError as error:
        raise DownloadRefused(
            f"{kind}_cache_invalid", "Downloaded extension body is invalid UTF-8"
        ) from error
    if len(raw) > _CONTENT_BYTES_MAX:
        raise DownloadRefused(
            f"{kind}_cache_invalid", "Downloaded extension body is too large"
        )
    verify(raw, receipt["sha256"])
    return receipt


def names(kind: str) -> tuple[str, ...]:
    root = _root(kind)
    if not root.exists():
        return ()
    candidates = list(islice(root.iterdir(), _ENTRIES_MAX + 1))
    if len(candidates) > _ENTRIES_MAX:
        raise DownloadRefused(
            f"{kind}_cache_limit",
            f"Downloaded extension cache exceeds {_ENTRIES_MAX} entries",
        )
    return tuple(sorted(path.stem for path in candidates if path.suffix == ".json"))


def read(kind: str, name: str) -> str:
    validate_name(name)
    receipt = _receipt(kind, _root(kind) / (name + ".json"))
    if receipt is None:
        raise DownloadRefused(
            f"{kind}_not_installed",
            f"{kind.title()} {name} is not installed. Retry its download with the Synth release pins.",
        )
    return receipt["content"]


def download(
    kind: str,
    name: str,
    commit: str,
    sha256: str,
    *,
    source_path: str,
    validate: Callable[[str, str], object],
    offline: bool,
) -> dict[str, str]:
    validate_name(name)
    root = _root(kind)
    target = root / (name + ".json")
    prior = _receipt(kind, target)
    if prior is not None and prior["commit"] == commit and prior["sha256"] == sha256:
        validate(name, prior["content"])
        return {kind: name, "commit": commit, "sha256": sha256}
    if len(names(kind)) >= _ENTRIES_MAX:
        raise DownloadRefused(
            f"{kind}_cache_limit",
            f"Downloaded extension cache already holds {_ENTRIES_MAX} entries",
        )
    if prior is not None:
        raise DownloadRefused(
            f"{kind}_revision_conflict",
            f"{kind.title()} {name} already has a different pinned revision",
        )
    raw = fetch(
        commit,
        source_path,
        sha256,
        bytes_max=_CONTENT_BYTES_MAX,
        offline=offline,
    )
    try:
        content = raw.decode("utf-8")
    except UnicodeError as error:
        raise DownloadRefused(
            f"{kind}_manifest_invalid", "Downloaded extension is invalid UTF-8"
        ) from error
    validate(name, content)
    root = _root(kind, create=True)
    payload = {
        "schema": f"synth-code.downloaded-{kind}.v1",
        "commit": commit,
        "sha256": sha256,
        "content": content,
    }
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=root
        ) as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
            try:
                os.link(stream.name, target)
            except FileExistsError as error:
                if _receipt(kind, target) != payload:
                    raise DownloadRefused(
                        f"{kind}_revision_conflict",
                        f"{kind.title()} {name} was installed concurrently",
                    ) from error
    except OSError as error:
        raise DownloadRefused(
            f"{kind}_cache_unwritable", f"Cannot retain downloaded extension {name}"
        ) from error
    return {kind: name, "commit": commit, "sha256": sha256}
