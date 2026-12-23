"""Read run-scoped content using bounded pages and verify its durable reference."""

from __future__ import annotations

import hashlib

from .limits import LIMITS

__all__ = ["read_blob"]

_PAGE_BYTES = LIMITS.blob_read_page_bytes


def read_blob(client, reference: dict) -> bytes:
    size = reference["bytes"]
    digest = reference["sha256"]
    if type(size) is not int or size < 0 or not isinstance(digest, str):
        raise ValueError("Invalid blob reference")
    body = bytearray()
    while True:
        offset = len(body)
        page = client.send("read_blob", sha256=digest, offset=offset, limit=_PAGE_BYTES)
        if page["bytes"] != size or page["offset"] != offset:
            raise ValueError("Blob page disagrees with its reference")
        part = bytes.fromhex(page["hex"])
        if len(part) != min(_PAGE_BYTES, size - offset):
            raise ValueError("Incomplete blob page")
        body.extend(part)
        if len(body) == size:
            break
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("Blob content digest mismatch")
    return bytes(body)
