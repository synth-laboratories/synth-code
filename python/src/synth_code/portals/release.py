"""Static public projections. A local edit never invokes a hosted operation."""

import json
import re
from dataclasses import dataclass
from hashlib import sha256

from .web import STYLE, section

PRIVATE = re.compile(
    r"(?i)(?:file:|(?:^|[\s\"'])/(?:Users|home|private|tmp|var|etc|root|mnt)/|~/|[a-z]:\\|localhost|127\.0\.0\.1|\.sock\b|\bbearer\s+|\b(?:password|secret|token|api[_-]?key)\s*[=:]|\b(?:sk-|ghp_|github_pat_)\S+|BEGIN .*PRIVATE KEY)"
)


@dataclass(frozen=True)
class Bundle:
    html: str
    revision: int
    pages: tuple[str, ...]

    @property
    def manifest(self):
        return {
            "format": "synth.portal.release/1",
            "revision": self.revision,
            "pages": self.pages,
            "sha256": sha256(self.html.encode()).hexdigest(),
            "bytes": len(self.html.encode()),
        }


def static_snapshot(portal, rev, pages):
    snapshot = portal.call("project", rev=rev, pages=list(pages))
    projected = snapshot["pages"]
    if any(
        b["kind"] in ("slider", "form", "choice") or b.get("editable")
        for p in projected
        for b in p["blocks"]
    ):
        raise ValueError("interactive_content")
    if PRIVATE.search(json.dumps(projected, ensure_ascii=False)):
        raise ValueError("private_content")
    return snapshot


def freeze(portal, rev, pages):
    """Exclude document title, unselected blocks, programs and session metadata."""
    projected = static_snapshot(portal, rev, pages)["pages"]
    content = (
        "<!doctype html>"
        + STYLE
        + "<title>Synth Portal</title><main>"
        + "".join(map(section, projected))
        + "</main>"
    )
    if len(content.encode()) > 256 * 1024:
        raise ValueError("release_too_large")
    return Bundle(content, rev, tuple(pages))


def upload(portal, rev, pages, *, approved_sha256, notebook, cursor, consent):
    """Owner-only entry point. Invoke once after preview and destination approval."""
    from synth_code.artifacts import publish_content

    bundle = freeze(portal, rev, pages)
    if bundle.manifest["sha256"] != approved_sha256:
        raise ValueError("preview_changed")
    return publish_content(
        portal.client,
        notebook,
        cursor,
        bundle.html,
        "Selected portal pages",
        consent,
        title="Synth Portal",
    )


def audience(client, seq, *, approved_sha256, action, consent=None):
    from synth_code.artifacts import publication_at, share

    if (
        action not in ("share-org", "revoke")
        or publication_at(client, seq).record.sha256 != approved_sha256
    ):
        raise ValueError("audience_mismatch")
    return share(client, seq, consent, revoke=action == "revoke")
