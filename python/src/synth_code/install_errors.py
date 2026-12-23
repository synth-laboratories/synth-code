"""Why an install or update stopped, in the words the user reads.

Ships beside installer.py on the release site, so it imports the standard library only.
"""

from __future__ import annotations

import errno
import json
import ssl
import sys
import time
from urllib.error import HTTPError, URLError

__all__ = ["InstallRefused", "connection_refusal", "print_refusal", "write_refusal"]

# OpenSSL's X509_V_ERR_CERT_NOT_YET_VALID and X509_V_ERR_CERT_HAS_EXPIRED.
CERTIFICATE_DATE_ERRORS = frozenset({9, 10})


class InstallRefused(RuntimeError):
    def __init__(self, code: str, stage: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.stage = stage

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code, "service": "installer", "stage": self.stage, "detail": str(self),
        }


def print_refusal(refusal: InstallRefused) -> None:
    """A sentence for a person at a terminal, one JSON line for a program."""
    if sys.stderr.isatty():
        print(f"\n{refusal}", file=sys.stderr)
    else:
        print(json.dumps({"error": refusal.payload()}), file=sys.stderr)


def connection_refusal(stage: str, host: str, cause: OSError) -> InstallRefused:
    """Name why `host` did not answer. The stage says what was being fetched."""
    reason = cause.reason if isinstance(cause, URLError) else cause
    if isinstance(cause, HTTPError):
        return InstallRefused("site_refused", stage, f"{host} answered HTTP {cause.code}. Try again later.")
    if isinstance(reason, ssl.SSLCertVerificationError):
        if reason.verify_code in CERTIFICATE_DATE_ERRORS:
            now = time.strftime("%Y-%m-%d %H:%M")
            return InstallRefused("certificate_date_invalid", stage, (
                f"The certificate of {host} is not valid at this computer's time, {now}. "
                "If the time is wrong, correct it and try again."
            ))
        return InstallRefused("connection_untrusted", stage, (
            f"The connection to {host} is not trusted. A proxy or filter on this network may be reading it. "
            "Use another network, or set SSL_CERT_FILE to your organization's certificate file."
        ))
    return InstallRefused("network_unavailable", stage, (
        f"Could not reach {host}. Check the network connection and try again."
    ))


def write_refusal(stage: str, cause: OSError) -> InstallRefused:
    if cause.errno == errno.ENOSPC:
        return InstallRefused("disk_full", stage, "The disk is full. Free 1 GB and try again.")
    return InstallRefused("install_io_failed", stage, f"The installer could not use a file: {cause}.")
