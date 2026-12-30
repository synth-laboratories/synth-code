"""One request with a key to the real host: a checked address, a certificate for the host's own name, no redirect."""

from __future__ import annotations

import http.client
import socket
import ssl
from collections.abc import Callable, Mapping

from .egress_refusal import EgressRefused
from .egress_sites import HTTPS
from .key_refusal import KeyFault, KeyRefused
from .limits import LIMITS

__all__ = ("connect", "host_tls", "request")


def host_tls() -> ssl.SSLContext:
    """The usual checks: a trusted certificate for the host's own name."""
    import certifi

    return ssl.create_default_context(cafile=certifi.where())


def connect(host: str, dial: Callable[[str, int], socket.socket], tls: Callable[[], ssl.SSLContext]) -> ssl.SSLSocket:
    """Raises KeyRefused. Nothing of the key was sent then."""
    try:
        far = dial(host, HTTPS)
    except EgressRefused as refusal:
        raise KeyRefused(KeyFault.HOST_FAILED, detail=refusal.fault.value) from None
    far.settimeout(LIMITS.egress_idle_seconds)
    try:
        return tls().wrap_socket(far, server_hostname=host)
    except (OSError, ValueError) as error:  # An SSLError is an OSError.
        far.close()
        detail = "certificate" if isinstance(error, ssl.SSLCertVerificationError) else "tls"
        raise KeyRefused(KeyFault.HOST_FAILED, detail=detail) from None


def request(far: ssl.SSLSocket, host: str, method: str, path: str, headers: Mapping[str, str],
            body: bytes | None) -> http.client.HTTPResponse:
    """No error of the library passes: its words may hold the header that was sent."""
    link = http.client.HTTPConnection(host, HTTPS)
    link.sock, link.auto_open = far, 0
    try:
        link.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in headers.items():
            link.putheader(name, value)
        link.endheaders(body)
        reply = link.getresponse()
    except (OSError, http.client.HTTPException, ValueError):
        raise KeyRefused(KeyFault.HOST_FAILED) from None
    if (reply.getheader("Content-Encoding") or "identity").strip().lower() != "identity":
        raise KeyRefused(KeyFault.REPLY_ENCODED)
    return reply
