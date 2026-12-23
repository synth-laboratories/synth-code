"""Local decisions for the optional public reader. No network, model or account."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_outline import today_title
from .notebook_project import Block, NotebookProject, Page, new_id
from .notebook_studio import _validate_paths

__all__ = ("local",)

_REVISION = re.compile(r"cm_[0-9a-f]{32}")
_REFERENCE = re.compile(r"\b(?:cm|rev)_[0-9a-f]{32}\b")
_STOP = frozenset(
    [
        "what",
        "where",
        "which",
        "have",
        "were",
        "that",
        "these",
        "those",
        "when",
        "this",
        "then",
        "with",
        "from",
        "some",
        "into",
        "there",
        "would",
        "does",
        "only",
        "about",
        "because",
        "their",
        "under",
        "them",
        "than",
        "more",
        "show",
        "will",
    ]
)
_STORIES = LIMITS.notebook_community_stories
_SKIPPED = LIMITS.notebook_community_skipped
_RESULTS = frozenset({"answer", "partial", "replication", "formalization"})
_COUNTERS = frozenset({"negative", "counterexample", "challenge", "correction"})
_GROUPS = (("correction", _STORIES), ("result", 3), ("challenge", 2), ("problem", 1))


class CommunityError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _tokens(text: str) -> set[str]:
    return {v for v in re.findall(r"[^\W_]{3,48}", text.casefold()) if v not in _STOP}


def _lens(text: str) -> dict:
    if not isinstance(text, str) or not text.strip() or len(text) > 12000:
        raise CommunityError("select_note_text")
    refs = sorted(set(_REFERENCE.findall(text)))
    words = sorted(_tokens(_REFERENCE.sub(" ", text)))
    if len(refs) > LIMITS.notebook_community_references_max:
        # A lens of some of them would hide a correction to the ones left out.
        raise CommunityError("too_many_references")
    return {"terms": words[:LIMITS.notebook_community_terms_max], "refs": refs}


def _plain(v: object, size: int) -> str:
    if not isinstance(v, str) or len(v) > size:
        raise CommunityError("invalid_public_item")
    return " ".join(v.split())


def _group(item: dict, refs: set[str]) -> str | None:
    kind = item.get("kind")
    pins = item.get("sources")
    if not isinstance(kind, str) or not isinstance(pins, list) or len(pins) > 4:
        return None
    if any(not isinstance(p, dict) or p.get("state") != "public" for p in pins):
        return None
    identifiers = [item.get("target")]
    for pin in pins:
        identifiers.extend((pin.get("id"), pin.get("parent")))
    matches = any(isinstance(v, str) and v in refs for v in identifiers)
    if kind in _COUNTERS and matches:
        return "correction"
    if kind in _COUNTERS:
        return "challenge"
    if kind == "question" and item.get("open") is True and item.get("reviewed") is True:
        return "problem"
    if kind in _RESULTS and (item.get("checked") is True or item.get("cited") is True):
        return "result"
    return None


def _brief(request: dict) -> dict:
    items = request.get("items")
    hidden = request.get("dismissed", [])
    lens = request.get("lens", {})
    if (
        not isinstance(items, list)
        or len(items) > _STORIES
        or not isinstance(hidden, list)
        or len(hidden) > _SKIPPED
    ):
        raise CommunityError("brief_limit")
    if not isinstance(lens, dict) or not all(
        isinstance(lens.get(k, []), list) for k in ("refs", "terms")
    ):
        raise CommunityError("invalid_local_preference")
    citations = lens.get("refs", [])
    terms = lens.get("terms", [])
    if (
        len(citations) > LIMITS.notebook_community_references_max
        or len(terms) > LIMITS.notebook_community_terms_max
        or not all(isinstance(r, str) and _REFERENCE.fullmatch(r) for r in citations)
        or not all(isinstance(t, str) and 0 < len(t) <= LIMITS.notebook_community_term_chars_max for t in terms)
        or not all(isinstance(r, str) and _REVISION.fullmatch(r) for r in hidden)
    ):
        raise CommunityError("invalid_local_preference")
    refs = set(citations)
    preferences = set(terms)
    chosen = set(hidden)
    candidates = []
    for item in items:
        if not isinstance(item, dict):
            raise CommunityError("invalid_public_item")
        rev = _plain(item.get("revision"), 64)
        if not _REVISION.fullmatch(rev) or rev in chosen or rev != item.get("revision"):
            continue
        group = _group(item, refs)
        if group is None:
            continue
        chosen.add(rev)
        title = _plain(item.get("title"), 512)
        excerpt = _plain(item.get("excerpt"), 512)
        topic = _plain(item.get("topic"), 64)
        if not title or not excerpt:
            continue
        scope = _plain(item.get("context"), 1600)
        words = _tokens(f"{title} {excerpt} {topic} {scope}")
        matches = len(preferences & words)
        checked = item.get("checked") is True
        reasons = []
        if group == "correction":
            reasons.append("Cited revision")
        if matches:
            reasons.append(
                f"{matches} local " + ("match" if matches == 1 else "matches")
            )
        if checked:
            reasons.append("Independent check")
        if not reasons:
            reasons.append(
                {
                    "result": "Linked evidence",
                    "problem": "Screened open problem",
                    "challenge": "Contrary finding",
                }[group]
            )
        card = {
            "revision": rev,
            "group": group,
            "kind": item["kind"],
            "title": title,
            "excerpt": excerpt,
            "topic": topic,
            "context": scope,
            "reason": " · ".join(reasons),
            "provenance": _plain(item.get("provenance", "unknown"), 120),
        }
        score = min(8, matches) * 3 + 2 * int(checked) + int(item.get("cited") is True)
        candidates.append((score, card))
    candidates.sort(key=lambda pair: -pair[0])
    return {
        "items": [
            card
            for group, limit in _GROUPS
            for card in [v for _, v in candidates if v["group"] == group][:limit]
        ],
        "sample": len(items),
    }


def _save(owner: Path, request: dict) -> dict:
    revision = request.get("revision", "")
    if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
        raise CommunityError("invalid_public_revision")
    day = today_title()
    if day != request.get("day"):
        raise CommunityError("brief_expired")
    path = Path(request["project"])
    _validate_paths(path, owner)
    project = NotebookProject.open(path)
    snapshot = project.read()
    if snapshot.project_id != request.get("project_id"):
        raise CommunityError("project_changed")
    identity = "public-" + day + "-" + revision
    daily = [p for p in snapshot.pages if p.title == day]
    if len(daily) > 1:
        raise CommunityError("ambiguous_daily_page")
    for p in snapshot.pages:
        if any(b.id == identity for b in p.blocks):
            return {"page": p.id, "block": identity, "created": False}
    if snapshot.revision != request.get("base"):
        raise CommunityError("project_changed")
    page = daily[0] if daily else Page(new_id(), day, ())
    # Save a reference and a reviewed caption only. Keep claims, downloaded
    # evidence, local terms, and live links out of the portable project.
    title = _plain(request.get("title"), 512)
    caption = "".join(c if c.isalnum() or c in " ,.?-+" else " " for c in title)
    text = (
        "Research · " + cut_text(" ".join(caption.split()), LIMITS.notebook_community_caption_chars) + "\nSynth Cloud · " + revision
    )
    metadata = json.dumps(
        {"community_revision": revision, "day": day},
        sort_keys=True,
        separators=(",", ":"),
    )
    block = Block(identity, text, metadata=metadata)
    updated = replace(page, blocks=(*page.blocks, block))
    pages = (
        tuple(updated if p.id == page.id else p for p in snapshot.pages)
        if daily
        else (*snapshot.pages, updated)
    )
    project.save(snapshot.revision, title=snapshot.title, pages=pages)
    return {"page": page.id, "block": identity, "created": True}


def local(owner: Path, request: dict) -> dict:
    action = request["action"]
    if action == "lens":
        return _lens(request["selected"])
    if action == "brief":
        return _brief(request)
    if action == "save":
        return _save(owner, request)
    raise CommunityError("unknown_brief_action")
