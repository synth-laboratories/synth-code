"""Project-scoped local links, search and navigation for SUB-869."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from enum import StrEnum

from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_line_marks import in_code, line_task, name_spans
from .notebook_page_blocks import code_spans, in_fence
from .notebook_project import Block, NotebookProject, Page, ProjectSnapshot

__all__ = [
    "SHOWN_LINKS",
    "Anchor",
    "Link",
    "LinkState",
    "NavigationHistory",
    "NotebookLinks",
    "SearchHit",
    "UnlinkedMention",
    "new_page_name",
    "pages_named",
    "plain_annotation",
    "unlinked_mentions",
]

_TOKEN = re.compile(
    r"\{\{embed:\s*\(\(([^()\n]{1,1024})\)\)\s*\}\}|\[\[([^\[\]\n]{1,1024})\]\]|\(\(([^()\n]{1,1024})\)\)"
)
_LIMIT = LIMITS.notebook_links_limit
_HISTORY_MAX = LIMITS.notebook_links_history_max
_EXCERPT_MAX = LIMITS.notebook_links_excerpt_max
_PARENT_TEXT_MAX = LIMITS.notebook_links_parent_text_max
_MAX_BREADCRUMB_DEPTH = LIMITS.notebook_links_max_breadcrumb_depth
_MAX_BREADCRUMBS = LIMITS.notebook_links_max_breadcrumbs
SHOWN_LINKS = LIMITS.notebook_links_shown  # A block with more links shows the rest as they were typed.
_READING_DEPTH = LIMITS.notebook_links_reading_depth  # A reference inside a reference is still read. One inside that is an ellipsis.
_BLOCK_GONE = "Block not found"


def plain_annotation(text: str) -> str:
    """Annotations have no identity bindings. Never follow their inline references. Fenced code has none."""
    code = code_spans(text)
    return _TOKEN.sub(lambda match: match[0] if in_fence(code, match.start()) else "[Unavailable reference]", text)


class LinkState(StrEnum):
    RESOLVED = "resolved"
    MISSING = "missing"
    AMBIGUOUS = "ambiguous"
    OUTSIDE_PROJECT = "outside_project"
    REVISION_UNAVAILABLE = "revision_unavailable"


@dataclass(frozen=True, slots=True)
class Anchor:
    project_id: str
    page_id: str
    block_id: str | None = None
    revision: str | None = None

    @property
    def target_id(self) -> str:
        return self.block_id or self.page_id


def _page_name(token: str) -> str:
    """The title a token was written with: `[[Title]]`, `[[Title|id]]`, or the bare name of a tag or a key."""
    return token.removeprefix("[[").removesuffix("]]").rsplit("|", 1)[0].strip()


def pages_named(snapshot: ProjectSnapshot, title: str) -> tuple[Page, ...]:
    """The pages that a link with this name can mean. Capital and small letters are the same."""
    name = title.casefold()
    return tuple(page for page in snapshot.pages if page.title.casefold() == name)


def new_page_name(snapshot: ProjectSnapshot, typed: str) -> str | None:
    """The name of the page that a link with the words TYPED can make. None when there is one, or no link can name it."""
    name = typed.strip()
    if "|" in name or _TOKEN.fullmatch(f"[[{name}]]") is None or pages_named(snapshot, name):
        return None
    return name


@dataclass(frozen=True, slots=True)
class SearchHit:
    anchor: Anchor
    title: str
    excerpt: str


@dataclass(frozen=True, slots=True)
class Link:
    source: Anchor
    token: str
    start: int
    end: int
    kind: str
    state: LinkState
    target: Anchor | None = None
    page_title: str = ""
    parent_text: str | None = None
    breadcrumbs: tuple[str, ...] = ()
    excerpt: str = ""


@dataclass(frozen=True, slots=True)
class UnlinkedMention:
    source: Anchor
    target: Anchor
    matched_text: str
    start: int
    end: int
    page_title: str
    parent_text: str | None = None
    breadcrumbs: tuple[str, ...] = ()
    excerpt: str = ""


class NotebookLinks:
    """Derive all results from one authorized snapshot, including pending edits.

    The caller supplies an already authorized snapshot. This service never opens
    external projects, reads source file paths or loads an historical revision.
    """

    def __init__(self, snapshot: ProjectSnapshot, *, parse_sources: frozenset[str] | None = None):
        self.snapshot = snapshot
        self.pages: dict[str, Page] = {}
        self.blocks: dict[str, Block] = {}
        self.anchors: dict[str, Anchor] = {}
        self._names: dict[str, list[str]] = {}
        self._metadata: dict[str, dict] = {}
        self._incoming: dict[str, list[Link]] = {}
        self._outgoing: dict[str, tuple[Link, ...]] = {}
        self._ancestor_cache: dict[str, tuple[str, ...]] = {}
        for page in snapshot.pages:
            self.pages[page.id] = page
            self.anchors[page.id] = Anchor(snapshot.project_id, page.id)
            self._names.setdefault(page.title.casefold(), []).append(page.id)
            for block in page.blocks:
                self.blocks[block.id] = block
                self.anchors[block.id] = Anchor(snapshot.project_id, page.id, block.id)
                metadata = json.loads(block.metadata) if block.metadata else {}
                if not isinstance(metadata, dict):
                    raise TypeError("block metadata must be an object")
                self._metadata[block.id] = metadata
        for block_id, block in self.blocks.items():
            if parse_sources is not None and block_id not in parse_sources:
                continue
            text = block.text
            if not any(mark in text for mark in ("[[", "((", "#", "::")):
                continue
            links = tuple(self._parse(block_id))
            if not links:
                continue
            self._outgoing[block_id] = links
            for link in links:
                if link.state == LinkState.RESOLVED and link.target is not None:
                    self._incoming.setdefault(link.target.target_id, []).append(link)

    def locate(self, target_id: str) -> Anchor | None:
        return self.anchors.get(target_id)

    def resolve(self, link: Link | Anchor) -> Page | Block | None:
        anchor = link.target if isinstance(link, Link) else link
        if isinstance(link, Link) and (
            link.state != LinkState.RESOLVED or link.source.project_id != self.snapshot.project_id
        ):
            return None
        if anchor is None or anchor.project_id != self.snapshot.project_id:
            return None
        if anchor.revision not in (None, self.snapshot.revision):
            return None
        current = self.locate(anchor.target_id)
        if current is None:
            return None
        if anchor.revision is not None and current.page_id != anchor.page_id:
            return None
        if anchor.block_id is not None:
            return self.blocks.get(anchor.block_id)
        return self.pages.get(anchor.page_id)

    def links_from(self, block_id: str) -> tuple[Link, ...]:
        return self._outgoing.get(block_id, ())

    def backlinks(self, target_id: str) -> tuple[Link, ...]:
        return tuple(self._incoming.get(target_id, ()))

    def unlinked_mentions(self, page_id: str, limit: int = 50) -> tuple[UnlinkedMention, ...]:
        """Return bounded, deterministic unlinked phrase mentions of a target page."""
        _check_limit(limit)
        if not isinstance(page_id, str):
            raise TypeError("page_id must be a string")
        target_page = self.pages.get(page_id)
        if target_page is None:
            return ()
        phrase = target_page.title.strip()
        if not phrase:
            return ()
        needle_cf = phrase.casefold()
        pattern = _phrase_pattern(phrase)
        target_anchor = self.anchors[page_id]
        mentions: list[UnlinkedMention] = []
        for page in self.snapshot.pages:
            if page.id == page_id:
                continue
            for block in page.blocks:
                if needle_cf not in block.text.casefold():
                    continue
                outgoing = self._outgoing.get(block.id, ())
                if outgoing and _links_to_page(outgoing, page_id, needle_cf):
                    continue
                found = _first_unmasked_match(pattern, block.text, outgoing)
                if found is None:
                    continue
                start, end = found
                page_title, parent_text, breadcrumbs = self._block_context(block.id)
                mentions.append(
                    UnlinkedMention(
                        source=self.anchors[block.id],
                        target=target_anchor,
                        matched_text=block.text[start:end],
                        start=start,
                        end=end,
                        page_title=page_title,
                        parent_text=parent_text,
                        breadcrumbs=breadcrumbs,
                        excerpt=_span_excerpt(block.text, start, end),
                    )
                )
                if len(mentions) == limit:
                    return tuple(mentions)
        return tuple(mentions)

    def embed(self, link: Link) -> str | None:
        """Return a single level of live text. Nested tokens remain literal."""
        if link.kind != "embed":
            return None
        block = self.resolve(link)
        return block.text if isinstance(block, Block) else None

    def reading(self, link: Link, limit: int) -> str:
        """The words that stand for LINK where a block is read. Never an id, never the name of a state."""
        return self._reading(link, limit, _READING_DEPTH)

    def reading_text(self, block_id: str, limit: int) -> str:
        """The first LIMIT characters of a block as one line, with the words of its links."""
        return self._reading_text(block_id, limit, _READING_DEPTH)

    def _reading(self, link: Link, limit: int, depth: int) -> str:
        target = self.resolve(link)
        if link.kind == "page":
            return _snippet_head(target.title if isinstance(target, Page) else _page_name(link.token), limit)
        if not isinstance(target, Block):
            return _BLOCK_GONE
        return self._reading_text(target.id, limit, depth - 1) if depth else "…"

    def _reading_text(self, block_id: str, limit: int, depth: int) -> str:
        text = self.blocks[block_id].text
        task = line_task(text)
        parts: list[str] = [] if task is None else [f"{task.state} "]
        size = 0
        start = 0 if task is None else task.end
        for link in self.links_from(block_id)[:SHOWN_LINKS]:
            if link.start < start:
                continue
            if size > limit:
                break
            parts += [text[start : link.start][: limit + 1], self._reading(link, limit, depth)]
            size += len(parts[-2]) + len(parts[-1])
            start = link.end
        parts.append(text[start:][: limit + 1])
        return _snippet_head(" ".join("".join(parts).split()), limit)

    def display_text(self, block_id: str) -> str:
        """Human-readable, one-level projection. Never save or quote this as source."""
        text = self.blocks[block_id].text
        outgoing = self.links_from(block_id)
        if not outgoing or len(text) > 4096 or len(outgoing) > SHOWN_LINKS:
            return text
        parts = []
        start = 0
        code = code_spans(text)
        for link in outgoing:
            if in_fence(code, link.start):
                continue
            parts.append(text[start : link.start])
            target = self.resolve(link)
            if isinstance(target, Page):
                title = target.title[:_PARENT_TEXT_MAX]
                parts.append(f"[[{title}]]" if link.token.startswith("[[") else title)
            elif isinstance(target, Block):
                limit = 320 if link.kind == "embed" else 72
                excerpt = target.text[:limit] + ("…" if len(target.text) > limit else "")
                if link.kind == "embed":
                    parts.append(f"↳ {excerpt}")
                else:
                    parts.append(f"(({excerpt}))")
            else:
                name = _page_name(link.token)
                shown = f"[[{name}]]" if link.token.startswith("[[") else name
                parts.append(shown if link.kind == "page" else _BLOCK_GONE)
            start = link.end
        parts.append(text[start:])
        return "".join(parts)

    def bind(self, block_id: str) -> Block:
        """Persist a resolved page token's ID even if its displayed title changes.

        Only present tokens survive a bind pass. Keep bindings for missing IDs
        so a deleted page cannot silently resolve to a replacement by title.
        """
        block = self.blocks[block_id]
        metadata = dict(self._metadata[block_id])
        bindings = self._bindings(block_id)
        selected = {}
        for link in self.links_from(block_id):
            if link.kind != "page":
                continue
            if link.token in bindings:
                selected[link.token] = bindings[link.token]
            elif link.target is not None and link.state == LinkState.RESOLVED:
                selected[link.token] = {
                    "project_id": self.snapshot.project_id,
                    "target_id": link.target.target_id,
                }
        metadata["notebook_links"] = selected
        return replace(block, metadata=json.dumps(metadata, sort_keys=True, separators=(",", ":")))

    def search(self, query: str, limit: int = 50) -> tuple[SearchHit, ...]:
        needle = query.strip().casefold()
        _check_limit(limit)
        if not needle:
            return ()
        results = []
        for page in self.snapshot.pages:
            if needle in page.title.casefold():
                results.append(SearchHit(self.anchors[page.id], page.title, cut_text(page.title, LIMITS.notebook_excerpt_chars)))
                if len(results) == limit:
                    return tuple(results)
            for block in page.blocks:
                if needle in block.text.casefold():
                    results.append(self._block_hit(page, block, needle))
                    if len(results) == limit:
                        return tuple(results)
        return tuple(results)

    def complete(
        self, prefix: str, kind: str = "reference", limit: int = 20
    ) -> tuple[SearchHit, ...]:
        _check_limit(limit)
        if kind not in ("page", "block", "reference"):
            raise ValueError("unsupported completion kind")
        needle = prefix.casefold()
        hits = []
        inside = []
        # A prefix or stable ID outranks a phrase halfway through an earlier note.
        # Keep both lists bounded, including on graphs with many repeated terms.
        for page in self.snapshot.pages:
            if kind != "block":
                title = page.title.casefold()
                if title.startswith(needle) or (len(inside) < limit and needle in title):
                    group = hits if title.startswith(needle) else inside
                    group.append(SearchHit(self.anchors[page.id], page.title, cut_text(page.title, LIMITS.notebook_excerpt_chars)))
                if len(hits) == limit:
                    return tuple(hits)
            if kind == "page":
                continue
            for block in page.blocks:
                text = block.text.casefold()
                if text.startswith(needle) or block.id.casefold().startswith(needle):
                    hits.append(self._block_hit(page, block, needle))
                    if len(hits) == limit:
                        return tuple(hits)
                elif len(inside) < limit and needle in text:
                    inside.append(self._block_hit(page, block, needle))
        return tuple(hits + inside[: limit - len(hits)])

    def ancestors(self, block_id: str) -> tuple[Anchor, ...]:
        """Return collapsed ancestors in outermost-first order for navigation."""
        seen = {block_id}
        path = []
        anchor = self.anchors.get(block_id)
        if anchor is None:
            return ()
        parent = self._metadata.get(block_id, {}).get("parent_id")
        while isinstance(parent, str) and parent in self.blocks and parent not in seen:
            target = self.anchors[parent]
            if target.page_id != anchor.page_id:
                break
            seen.add(parent)
            metadata = self._metadata[parent]
            if metadata.get("collapsed") is True:
                path.append(target)
            parent = metadata.get("parent_id")
        return tuple(reversed(path))

    def _ancestor_texts(self, block_id: str) -> tuple[str, ...]:
        cached = self._ancestor_cache.get(block_id)
        if cached is not None:
            return cached
        anchor = self.anchors.get(block_id)
        if anchor is None:
            return ()
        page_id = anchor.page_id
        chain: list[str] = []
        seen: set[str] = {block_id}
        prefix: tuple[str, ...] = ()
        cycled_or_truncated = False
        parent = self._metadata.get(block_id, {}).get("parent_id")
        while (
            isinstance(parent, str)
            and parent in self.blocks
            and self.anchors[parent].page_id == page_id
        ):
            if parent in seen:
                cycled_or_truncated = True
                break
            hit = self._ancestor_cache.get(parent)
            if hit is not None:
                prefix = (*hit, _snippet_head(self.blocks[parent].text, _PARENT_TEXT_MAX))
                break
            seen.add(parent)
            chain.append(parent)
            if len(chain) >= _MAX_BREADCRUMB_DEPTH:
                cycled_or_truncated = True
                break
            parent = self._metadata[parent].get("parent_id")
        if cycled_or_truncated:
            result = tuple(
                _snippet_head(self.blocks[node].text, _PARENT_TEXT_MAX)
                for node in reversed(chain)
            )
            return result[-_MAX_BREADCRUMBS:]
        running = prefix
        for node in reversed(chain):
            self._ancestor_cache[node] = running[-_MAX_BREADCRUMBS:]
            running = (*running, _snippet_head(self.blocks[node].text, _PARENT_TEXT_MAX))
        final = running[-_MAX_BREADCRUMBS:]
        self._ancestor_cache[block_id] = final
        return final

    def _block_context(self, block_id: str) -> tuple[str, str | None, tuple[str, ...]]:
        page_title = self.pages[self.anchors[block_id].page_id].title
        ancestors = self._ancestor_texts(block_id)
        parent_text = ancestors[-1] if ancestors else None
        return page_title, parent_text, (page_title, *ancestors)

    def _block_hit(self, page: Page, block: Block, query: str) -> SearchHit:
        position = block.text.casefold().find(query)
        start = max(0, position - 60)
        excerpt = block.text[start : start + 240]
        return SearchHit(self.anchors[block.id], page.title, excerpt)

    def _bindings(self, block_id: str) -> dict:
        bindings = self._metadata[block_id].get("notebook_links", {})
        return bindings if isinstance(bindings, dict) else {}

    def _parse(self, block_id: str):
        source = self.anchors[block_id]
        text = self.blocks[block_id].text
        bindings = self._bindings(block_id)
        context: tuple[str, str | None, tuple[str, ...]] | None = None
        task = line_task(text)
        code = code_spans(text)
        for start, end, kind, label in self._tokens(text):
            token = text[start:end]
            state, target = self._target(kind, label, bindings.get(token))
            if state is LinkState.MISSING and token not in bindings and in_fence(code, start):
                continue  # `a[[1, 2]]` is code. A name that leads somewhere stays a link, so an export still hides it.
            if task is not None and start < task.end and state != LinkState.RESOLVED:
                continue  # A box lists its line on the page TODO when there is one, and never asks for that page.
            if context is None:
                context = self._block_context(block_id)
            page_title, parent_text, breadcrumbs = context
            yield Link(
                source,
                token,
                start,
                end,
                kind,
                state,
                target,
                page_title=page_title,
                parent_text=parent_text,
                breadcrumbs=breadcrumbs,
                excerpt=_span_excerpt(text, start, end),
            )

    @staticmethod
    def _tokens(text: str) -> list[tuple[int, int, str, str]]:
        """Where the links of a text stand, their kind and the name they give, in order and never one in another."""
        found = []
        for match in _TOKEN.finditer(text):
            embed, page, block = match.groups()
            tag = page is not None and text[: match.start()].endswith("#")
            if tag and in_code(text, match.start()):
                continue
            kind = "embed" if embed is not None else "page" if page is not None else "block"
            found.append((match.start(), match.end(), kind, (embed or page or block).strip()))
        names = [
            (span.start, span.end, "page", text[span.start : span.end])
            for span in name_spans(text)
            if not any(span.start < end and start < span.end for start, end, _, _ in found)
        ]
        return sorted(found + names)

    def _target(self, kind: str, label: str, binding: object) -> tuple[LinkState, Anchor | None]:
        target_id = label
        if kind == "page":
            if binding is not None:
                if not isinstance(binding, dict):
                    return LinkState.MISSING, None
                if binding.get("project_id") != self.snapshot.project_id:
                    return LinkState.OUTSIDE_PROJECT, None
                target_id = binding.get("target_id")
            elif "|" in label:
                _, target_id = label.rsplit("|", 1)
            else:
                candidates = self._names.get(label.casefold(), [])
                if len(candidates) > 1:
                    return LinkState.AMBIGUOUS, None
                if not candidates:
                    return LinkState.MISSING, None
                target_id = candidates[0]
            targets = self.pages
        else:
            targets = self.blocks
        if not isinstance(target_id, str) or target_id not in targets:
            return LinkState.MISSING, None
        return LinkState.RESOLVED, self.anchors[target_id]


class NavigationHistory:
    """A bounded history for each project view with an optional second pane."""

    def __init__(self, project_id: str):
        self.project_id = project_id
        self._entries: list[Anchor] = []
        self._cursor = -1
        self.beside: Anchor | None = None

    @property
    def current(self) -> Anchor | None:
        if self._cursor < 0:
            return None
        return self._entries[self._cursor]

    def open(self, anchor: Anchor, *, beside: bool = False) -> Anchor:
        if anchor.project_id != self.project_id:
            raise ValueError("anchor outside navigation project")
        if beside:
            self.beside = anchor
            return anchor
        if self.current == anchor:
            return anchor
        self._entries = (self._entries[: self._cursor + 1] + [anchor])[-_HISTORY_MAX:]
        self._cursor = len(self._entries) - 1
        return anchor

    def back(self) -> Anchor | None:
        if self._cursor > 0:
            self._cursor -= 1
        return self.current

    def forward(self) -> Anchor | None:
        if self._cursor + 1 < len(self._entries):
            self._cursor += 1
        return self.current


def unlinked_mentions(
    project: NotebookProject | ProjectSnapshot | NotebookLinks,
    page_id: str,
    limit: int = 50,
) -> tuple[UnlinkedMention, ...]:
    """Find bounded, deterministic unlinked phrase mentions of a page across a project."""
    if isinstance(project, NotebookLinks):
        index = project
    elif isinstance(project, ProjectSnapshot):
        index = NotebookLinks(project)
    elif isinstance(project, NotebookProject):
        index = NotebookLinks(project.read())
    else:
        raise TypeError("expected NotebookProject, ProjectSnapshot, or NotebookLinks")
    return index.unlinked_mentions(page_id, limit=limit)


def _snippet_head(text: str, maximum: int) -> str:
    if len(text) <= maximum:
        return text
    return text[:maximum] + "…"


def _span_excerpt(text: str, start: int, end: int, maximum: int = _EXCERPT_MAX) -> str:
    if len(text) <= maximum:
        return text
    window_start = max(0, start - 60)
    return text[window_start : window_start + maximum]


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    left = r"(?<!\w)" if (phrase[0].isalnum() or phrase[0] == "_") else r"(?:^|(?<=[\s(\[{\"'/]))"
    right = (
        r"(?!\w)"
        if (phrase[-1].isalnum() or phrase[-1] == "_")
        else r"(?=$|[\s.,;:!?)\]}\"'/])"
    )
    return re.compile(left + re.escape(phrase) + right, re.IGNORECASE)


def _links_to_page(outgoing: tuple[Link, ...], page_id: str, needle_cf: str) -> bool:
    for link in outgoing:
        if link.kind != "page":
            continue
        if link.target is not None and link.target.page_id == page_id:
            return True
        if (
            link.token.startswith("[[")
            and link.token.endswith("]]")
            and link.token[2:-2].strip().casefold() == needle_cf
        ):
            return True
    return False


def _first_unmasked_match(
    pattern: re.Pattern[str], text: str, outgoing: tuple[Link, ...]
) -> tuple[int, int] | None:
    for match in pattern.finditer(text):
        start, end = match.start(), match.end()
        if any(start < link.end and end > link.start for link in outgoing):
            continue
        return start, end
    return None


def _check_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= _LIMIT:
        raise ValueError("result limit outside supported range")
