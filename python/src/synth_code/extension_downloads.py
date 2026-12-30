"""Fetch exact Synth Code extension revisions from the public Synth repository."""

from __future__ import annotations

import hashlib
import hmac
import re

from .limits import LIMITS

__all__ = ("DownloadRefused", "fetch", "validate_name", "verify")

_REPOSITORY = "https://raw.githubusercontent.com/synth-laboratories/synth-code"
_TIMEOUT_SECONDS = LIMITS.extension_download_timeout_seconds


class DownloadRefused(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(detail)


def verify(content: bytes, sha256: str) -> None:
    if re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise DownloadRefused(
            "extension_pin_invalid", "Use the full SHA-256 from the Synth release lock"
        )
    if not hmac.compare_digest(hashlib.sha256(content).hexdigest(), sha256):
        raise DownloadRefused(
            "extension_integrity_failed",
            "The extension bytes differ from the pinned SHA-256",
        )


def fetch(
    commit: str, path: str, sha256: str, *, bytes_max: int, offline: bool
) -> bytes:
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise DownloadRefused(
            "extension_pin_invalid", "Use the full commit from the Synth release lock"
        )
    if re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise DownloadRefused(
            "extension_pin_invalid", "Use the full SHA-256 from the Synth release lock"
        )
    if offline:
        raise DownloadRefused(
            "extension_not_installed",
            "Reconnect and retry the pinned download without --offline",
        )
    # Reading the installed pack inventory never needs the network client.
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, file, code, message, headers, new_url):
            raise DownloadRefused(
                "extension_redirect_refused", "The Synth repository redirected the download"
            )

    url = f"{_REPOSITORY}/{commit}/{path}"
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(url, timeout=_TIMEOUT_SECONDS) as response:
            content = response.read(bytes_max + 1)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise DownloadRefused(
                "extension_not_published", f"No Synth extension at {commit}/{path}"
            ) from error
        raise DownloadRefused(
            "extension_download_failed", f"Synth repository returned HTTP {error.code}"
        ) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise DownloadRefused(
            "extension_not_installed",
            "The pinned extension is unavailable offline. Reconnect and retry the download.",
        ) from error
    if len(content) > bytes_max:
        raise DownloadRefused(
            "extension_size_limit", "The extension exceeds the maximum download size"
        )
    verify(content, sha256)
    return content


def validate_name(name: str) -> None:
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name) is None:
        raise DownloadRefused(
            "extension_name_invalid", "Use a lowercase extension name"
        )
