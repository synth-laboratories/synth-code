"""Explicit, private Portal evidence export. No renderer executes during import."""

from __future__ import annotations

import json
import tempfile
from hashlib import sha256
from pathlib import Path

from . import Portal
from .trajectory import sync

__all__ = ["bundle", "revisions"]


def bundle(client, name, *, images=None):
    """Bind owner-selected snapshots and optional (digest, host) image receipts."""
    from synth_containers.tracing.adapters.atif_v2 import archive
    from synth_containers.tracing.trajectory import NS, Journal, encode

    if not name:
        raise ValueError("Select one portal")
    with tempfile.TemporaryDirectory() as tmp:
        journal = Journal(Path(tmp) / "portal", client.run)
        blobs = {}
        seen = set()
        try:
            sync(client, journal, portal_name=name)
            enriched = Journal(Path(tmp) / "bound", client.run)
            try:
                for row in journal.rows():
                    meta = row["event"]["extensions"][NS]
                    fields = meta["fields"]
                    if "revision" in fields:
                        snap = Portal(client, name).inspect(fields["revision"])
                        if snap["digest"] != fields["document_digest"]:
                            raise ValueError("Document changed during export")
                        body = encode(snap["document"])
                        digest = sha256(body).hexdigest()
                        blobs[digest] = body
                        fields["artifact_sha256"] = digest
                        if images and snap["digest"] in images:
                            from ..panel_screenshot import validate_png_bytes

                            refs = {}
                            for host, (claimed, data) in images[snap["digest"]].items():
                                if (
                                    host not in ("rex", "swift", "web")
                                    or sha256(data).hexdigest() != claimed
                                ):
                                    raise ValueError("Unexpected screenshot receipt")
                                validate_png_bytes(data)
                                refs[host] = claimed
                                blobs[claimed] = data
                                if sum(map(len, blobs.values())) > 24 << 20:
                                    raise ValueError("Screenshot budget")
                            seen.add(snap["digest"])
                            fields["screenshots"] = refs
                    enriched.append(row)
                if journal.head < 2 or set(images or {}) != seen:
                    raise ValueError("Missing Portal revision")
                return archive(enriched, blobs)
            finally:
                enriched.close()
        finally:
            journal.close()


def revisions(data: bytes, *, through=None):
    from synth_containers.tracing.adapters.atif_v2 import read_archive
    from synth_containers.tracing.trajectory import NS

    files = read_archive(data)

    def blob(key):
        return files[f"blobs/sha256/{key[:2]}/{key}"]

    for line in files["atif-e.jsonl"].splitlines():
        row = json.loads(line)
        if row["type"] != "event":
            continue
        e = row["event"]
        if through is not None and e["seq"] > through:
            break
        meta = e["extensions"][NS]
        if meta["kind"] == "portal.changed":
            fields = meta["fields"]
            doc = json.loads(blob(fields["artifact_sha256"]))
            if doc["schema"] != "synth.portal/1":
                raise ValueError("Unsupported source document")
            yield (
                fields["revision"],
                doc,
                {k: blob(h) for k, h in fields.get("screenshots", {}).items()},
            )
