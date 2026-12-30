"""Single-request Mac notebook bridge. See SUB-867 through SUB-869."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from synth_code.notebook_authorship import Authoring
from synth_code.notebook_authorship_review import owner_authoring
from synth_code.notebook_authorship_wire import CopiedError, TypedError, line_wire, page_authors, read_told
from synth_code.notebook_claim_standing import ClaimStanding, Weight, claim_standings
from synth_code.notebook_line_marks import line_task
from synth_code.notebook_links import SHOWN_LINKS, Anchor, Link, LinkState, NotebookLinks, SearchHit, new_page_name
from synth_code.notebook_outline import (
    OutlineEditor,
    OutlineError,
    OutlineErrorCode,
    block_metadata,
    today_title,
)
from synth_code.notebook_outline_html import with_html_levels
from synth_code.notebook_outline_ops import MovePosition, paste_structured_blocks, rank_autocomplete
from synth_code.notebook_page_access import end_page_access
from synth_code.notebook_page_blocks import holds_blocks, parts_wire
from synth_code.notebook_page_link import link_new_page
from synth_code.notebook_page_macros import macros_before
from synth_code.notebook_page_restore import is_day
from synth_code.notebook_project import NotebookProject, Page, ProjectError, ProjectSnapshot
from synth_code.notebook_step import StepChanged, take_back
from synth_code.notebook_templates import insert_template, templates
from synth_code.notebook_transport import offline
from synth_code.notebook_workspace import source_project

__all__ = ["respond"]

_QUESTION_FIELDS = {
    "assumptions",
    "subquestions",
    "possible_answers",
    "contrary_evidence",
    "change_conditions",
}
_FIELDS = {
    "action", "project", "projectID", "revision", "pageID", "blockID", "text", "suffix", "after", "change", "asked",
    "html", "copied", "typed",
}
_LISTS = frozenset({"search", "complete", "links", "backlinks", "claims"})
# Words dropped from a conversation. Without a word on whose they are, nobody is named.
_UNNAMED = frozenset({"capture-at"})
_LINK_CHARS = 320
_LINK_BYTES = 512 * 1024
_REFERENCES = 50
_ASKED_MAX = 64
# What a list of links says about one that cannot be opened.
_NO_TARGET = {
    LinkState.MISSING: "No page yet",
    LinkState.AMBIGUOUS: "More than one page",
    LinkState.OUTSIDE_PROJECT: "In another notebook",
    LinkState.REVISION_UNAVAILABLE: "Earlier version not found",
}


def _has_words(page: Page) -> bool:
    return any(block.text.strip() for block in page.blocks)


def _utf16(text: str) -> int:
    """The app counts text as the system does."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _shown_links(index: NotebookLinks, block_id: str) -> list[dict[str, Any]]:
    """Where each link of a block stands in its text, what it says, and where it leads."""
    text = index.blocks[block_id].text
    task = line_task(text)
    rows = []
    place = last = 0
    for link in index.links_from(block_id)[:SHOWN_LINKS]:
        if task is not None and link.start < task.end:
            continue  # The name in a box is not read as a link. The box is pressed.
        place += _utf16(text[last : link.start])
        start, last = place, link.end
        place += _utf16(link.token)
        rows.append(
            {
                "start": start,
                "end": place,
                "kind": link.kind,
                "state": link.state.value,
                "label": index.reading(link, _LINK_CHARS),
                "pageID": link.target.page_id if link.target else None,
                "blockID": link.target.block_id if link.target else None,
            }
        )
    return rows


def _sources(index: NotebookLinks, target_id: str) -> list[Anchor]:
    """The lines that link to a page or to a line, once each."""
    return list(dict.fromkeys(link.source for link in index.backlinks(target_id)))


def _linked_from(index: NotebookLinks, target_id: str) -> list[dict[str, Any]]:
    """The first of those lines, as a list shows them."""
    return [
        {
            "pageID": source.page_id,
            "blockID": source.block_id,
            "title": index.pages[source.page_id].title,
            "excerpt": index.reading_text(source.target_id, 240),
        }
        for source in _sources(index, target_id)[:_REFERENCES]
    ]


def _without_target(link: Link) -> dict[str, Any]:
    """A link in the list of a block's links that leads nowhere yet. A missing page can be made from it."""
    page = link.kind == "page"
    return {
        "pageID": link.source.page_id,
        "blockID": link.source.block_id if page and link.state is LinkState.MISSING else None,
        "title": link.token if page else "Reference",
        "excerpt": _NO_TARGET[link.state] if page else "Block not found",
        "state": link.state.value,
    }


class RequestError(ValueError):
    """Stable errors never include notebook prose."""


def _standings(
    project: NotebookProject, owner: Path, snapshot: ProjectSnapshot, page_id: str | None = None
) -> tuple[ClaimStanding, ...] | None:
    """The claims with a record, or None when a store of records cannot be read. A page opens without them."""
    try:
        return claim_standings(source_project(project, owner), owner, snapshot, page_id=page_id)
    except (ValueError, OSError, KeyError, TypeError):
        return None


def _shown_standing(claim: ClaimStanding | None) -> dict[str, Any] | None:
    if claim is None:
        return None
    return {"label": claim.label, "weight": claim.weight.value, "panel": "theory" if claim.is_formal else "evidence"}


def _open_claims(index: NotebookLinks, claims: tuple[ClaimStanding, ...]) -> list[dict[str, Any]]:
    """The claims that are not settled, the most pressing first, then as the notebook has them."""
    order = tuple(Weight)
    listed = sorted((claim for claim in claims if claim.needs_work), key=lambda claim: order.index(claim.weight))
    return [
        {
            "pageID": claim.page_id,
            "blockID": claim.block_id,
            "title": claim.label,
            "excerpt": index.reading_text(claim.block_id, 240),
        }
        for claim in listed
    ]


def _required(request: dict, name: str) -> str:
    value = request.get(name)
    if not isinstance(value, str) or not value:
        raise RequestError("missing_" + name)
    return value


def _block_id_list(raw: str) -> list[str]:
    values = json.loads(raw)
    if (
        not isinstance(values, list)
        or not values
        or len(values) > 4096
        or any(not isinstance(item, str) or not item for item in values)
    ):
        raise RequestError("invalid_block_ids")
    return values


def _question_details(raw: str) -> dict[str, list[str]]:
    values = json.loads(raw)
    if not isinstance(values, dict) or set(values) != _QUESTION_FIELDS:
        raise RequestError("invalid_question_details")
    for entries in values.values():
        if not isinstance(entries, list) or len(entries) > 64:
            raise RequestError("invalid_question_details")
        if any(
            not isinstance(entry, str) or not entry.strip() or len(entry) > 4096
            for entry in entries
        ):
            raise RequestError("invalid_question_details")
    return values


def _outcomes(project: NotebookProject, asked: str) -> list[dict[str, Any]]:
    """What became of changes whose answer was lost, by the names the app gave them."""
    names = asked.split(",")
    if len(names) > _ASKED_MAX:
        raise RequestError("invalid_request")
    found = (project.change(name) for name in names)
    return [
        {
            "id": item.id,
            "made": item.made,
            "before": item.before,
            "revision": item.revision,
            "addedBlockID": item.added_block_id,
        }
        for item in found
        if item is not None
    ]


def _save_question(
    project, editor, page_id: str, block_id: str, raw: str, change_id: str | None
) -> None:
    values = _question_details(raw)
    page = editor.page(page_id)
    block = next((item for item in page.blocks if item.id == block_id), None)
    if block is None:
        raise RequestError("missing_question_block")
    metadata = block_metadata(block)
    if "question" not in metadata:
        editor.promote_question(page_id, block_id, **values)
        return
    question = metadata["question"]
    if not isinstance(question, dict):
        raise RequestError("invalid_question_details")
    metadata["question"] = {**question, **values}
    updated = replace(block, metadata=json.dumps(metadata, sort_keys=True, separators=(",", ":")))
    changed = replace(
        page, blocks=tuple(updated if item.id == block_id else item for item in page.blocks)
    )
    current = editor.snapshot
    project.save(
        current.revision,
        title=current.title,
        pages=tuple(changed if item.id == page_id else item for item in current.pages),
        change_id=change_id,
    )


def _restored(project: NotebookProject, editor: OutlineEditor, page_id: str, deletion: str) -> tuple[Page, ...]:
    """The pages with the one that the change DELETION took away. What was written since stays."""
    made = project.change(deletion)
    if made is None or not made.made or made.before is None or made.revision is None:
        raise RequestError("page_deletion_unknown")
    before = project.revision(made.before)
    gone = next((page for page in before.pages if page.id == page_id), None)
    if gone is None:
        raise RequestError("page_deletion_unknown")
    try:
        pages = take_back(editor.snapshot, before, project.revision(made.revision))
    except StepChanged as error:
        raise RequestError("step_changed") from error
    _one_page_a_day(pages, editor.snapshot.pages)
    return pages


def _one_page_a_day(pages: tuple[Page, ...], now: tuple[Page, ...]) -> None:
    """A day has one page. One that comes back does not stand beside a page made for that day since."""
    held, titles = {page.id for page in now}, [page.title for page in pages]
    for page in pages:
        if page.id not in held and titles.count(page.title) > 1 and is_day(page.title):
            raise OutlineError(OutlineErrorCode.DAY_TAKEN, "daily page")


def _authoring(request: dict[str, Any], project: NotebookProject, owner: Path | None) -> Authoring:
    """The app's editor writes for the owner, but for the words it names as copied.

    With `typed` it names all that is new. What else a text has is then never taken for the owner's.
    """
    copied, typed, text = request.get("copied"), request.get("typed"), (request.get("text") or "")
    if request["action"] == "split":
        text += request.get("suffix") or ""
    if copied is None and typed is None and request["action"] in _UNNAMED:
        return Authoring()
    try:
        told = read_told(copied, typed, text, project, owner)
    except CopiedError as error:
        raise RequestError("invalid_copied_text") from error
    except TypedError as error:
        raise RequestError("invalid_typed_text") from error
    return owner_authoring(
        project, owner, copies=told.parts, is_told=typed is not None, pasted_text=text, is_store_away=told.is_store_away
    )


def respond(request: dict[str, Any], root: Path, owner: Path | None = None) -> dict[str, Any]:
    """Answer one request. Without an OWNER store a page cannot be deleted, because agents would keep it."""
    if not isinstance(request, dict) or request.keys() - _FIELDS:
        raise RequestError("invalid_request")
    if any(v is not None and not isinstance(v, str) for v in request.values()):
        raise RequestError("invalid_field")
    if not root.is_absolute() or _required(request, "project") != str(root):
        raise RequestError("wrong_project")
    action = _required(request, "action")
    project = NotebookProject.open(root)
    change_id = request.get("change")
    # Before the page is read, so that the page has every change that is said to be made.
    outcomes = _outcomes(project, asked) if (asked := request.get("asked")) else []
    editor = OutlineEditor(project, change_id=change_id, authoring=_authoring(request, project, owner))
    current = editor.snapshot
    if request.get("projectID") not in (None, current.project_id):
        raise RequestError("project_changed")
    page_id = request.get("pageID")
    matches = None
    new_page = None
    diagnostics = []
    focus = None
    day = datetime.now(UTC).astimezone().date()

    def days_page() -> str | None:
        return next((page.id for page in editor.snapshot.pages if page.title == today_title(day)), None)

    if action in _LISTS:
        links = NotebookLinks(current)
        if action == "search":
            hits = links.search(request.get("text") or "")
        elif action == "complete":
            candidates = rank_autocomplete(
                current,
                request.get("text") or "",
                kind=request.get("suffix") or "reference",
                limit=20,
                current_page_id=page_id,
                exclude_block_id=request.get("blockID"),
            )
            matches = [
                {
                    "pageID": item.page_id,
                    "blockID": item.block_id,
                    "title": item.title,
                    "excerpt": item.excerpt,
                }
                for item in candidates
            ]
            if request.get("suffix") == "page":
                new_page = new_page_name(current, request.get("text") or "")
            hits = None
        elif action == "claims":
            if owner is None:
                raise RequestError("missing_owner_store")
            claims = _standings(project, owner, current)
            if claims is None:
                raise RequestError("claim_records_unreadable")
            matches = _open_claims(links, claims)
            hits = None
        elif action == "backlinks":
            matches = _linked_from(links, request.get("blockID") or _required(request, "pageID"))
            hits = None
        else:
            hits = []
            for row in links.links_from(request.get("blockID") or _required(request, "pageID"))[:50]:
                anchor = row.target
                if anchor is None:
                    diagnostics.append(_without_target(row))
                    continue
                page = editor.page(anchor.page_id)
                block = links.resolve(anchor)
                excerpt = links.embed(row) if row.kind == "embed" else None
                if excerpt is None:
                    excerpt = getattr(block, "text", page.title)
                hits.append(SearchHit(anchor, page.title, excerpt[:240]))

        if hits is not None:
            matches = [
                {
                    "pageID": h.anchor.page_id,
                    "blockID": h.anchor.block_id,
                    "title": h.title,
                    "excerpt": h.excerpt,
                }
                for h in hits
            ] + diagnostics
    elif action == "today":
        daily = [p for p in current.pages if p.title == today_title(day)]
        if len(daily) > 1:
            raise RequestError("ambiguous_day")
        page_id = daily[0].id if daily else None
    elif action in ("page", "authors"):
        page_id = _required(request, "pageID")
    elif action in {
        "append",
        "edit",
        "promote",
        "split",
        "indent",
        "outdent",
        "page-create",
        "page-from-link",
        "link-new-page",
        "page-rename",
        "page-delete",
        "page-restore",
        "collapse",
        "expand",
        "merge",
        "join",
        "delete",
        "bulk-indent",
        "bulk-outdent",
        "bulk-delete",
        "bulk-move",
        "paste",
        "move",
        "move-block",
        "restore",
        "capture",
        "capture-at",
        "question-details",
        "template",
    }:
        if (
            _required(request, "projectID") != current.project_id
            or _required(request, "revision") != current.revision
        ):
            raise RequestError("stale_project_revision")
        if action == "capture":
            block = editor.capture_today(_required(request, "text"), day=day)
            if page_id is None:
                page_id = editor.today(day).id
                focus = block.id
        elif action == "restore":
            on_today = page_id in (None, days_page())
            historical = project.revision(_required(request, "text"))
            title, pages = historical.title, historical.pages
            # With the revision a change made, only that change is taken back.
            if after := request.get("after"):
                try:
                    title, pages = current.title, take_back(current, historical, project.revision(after))
                except StepChanged as error:
                    raise RequestError("step_changed") from error
            _one_page_a_day(pages, current.pages)
            project.save(current.revision, title=title, pages=pages, change_id=change_id)
            editor = OutlineEditor(project)
            # An undone page is gone. The page before it is shown again. A day stays open with its page or without it:
            # the page goes with the first line of the day and comes back with it.
            known = {page.id for page in editor.snapshot.pages}
            if page_id not in known:
                page_id = days_page() if on_today else next(iter({request.get("suffix")} & known), None)
        elif action == "page-create":
            page_id = editor.create_page(_required(request, "text")).id
        elif action == "page-from-link":
            source = _required(request, "pageID")
            opened = editor.create_linked_page(
                source, _required(request, "blockID"), _required(request, "text")
            )
            page_id = source if request.get("suffix") == "beside" else opened.id
        elif action == "capture-at":
            if page_id is None:
                focus = editor.capture_today(_required(request, "text"), day=day).id
                page_id = editor.today(day).id
            else:
                focus = editor.capture_at(
                    page_id, _required(request, "text"),
                    target_id=request.get("blockID"), position=request.get("suffix") or MovePosition.AFTER,
                ).id
        elif action == "page-delete":
            gone = editor.page(_required(request, "pageID"))
            if owner is None:
                raise RequestError("missing_owner_store")
            # First, so that a write that fails leaves an agent with less and never with more.
            end_page_access(project, owner, gone)
            editor.delete_page(gone.id)
            known = {page.id for page in editor.snapshot.pages}
            page_id = next(iter({request.get("suffix")} & known), None) or days_page()
        elif action == "page-restore":
            page_id = _required(request, "pageID")
            pages = _restored(project, editor, page_id, _required(request, "text"))
            project.save(current.revision, title=current.title, pages=pages, change_id=change_id)
            editor = OutlineEditor(project)
        elif action == "page-rename":
            editor.rename_page(_required(request, "pageID"), _required(request, "text"))
        elif action == "paste":
            page_id = _required(request, "pageID")
            pasted = with_html_levels(_required(request, "text"), request.get("html"))
            if holds_blocks(pasted):
                added = paste_structured_blocks(editor, page_id, pasted)
            else:
                added = editor.paste_outline(page_id, pasted)
            focus = added[0].id if added else None
        elif action == "bulk-indent":
            page_id = _required(request, "pageID")
            ids = _block_id_list(_required(request, "text"))
            editor.bulk_indent(page_id, ids)
        elif action == "bulk-outdent":
            page_id = _required(request, "pageID")
            ids = _block_id_list(_required(request, "text"))
            editor.bulk_outdent(page_id, ids)
        elif action == "bulk-delete":
            page_id = _required(request, "pageID")
            ids = _block_id_list(_required(request, "text"))
            editor.bulk_delete(page_id, ids)
        elif action == "bulk-move":
            page_id = _required(request, "pageID")
            editor.bulk_move(
                page_id,
                _block_id_list(_required(request, "text")),
                target_id=_required(request, "blockID"),
                position=_required(request, "suffix"),
            )
        elif action == "move-block":
            page_id = _required(request, "pageID")
            block_id = _required(request, "blockID")
            target_id = _required(request, "text")
            position = _required(request, "suffix")
            focus = editor.move_block(
                page_id, block_id, target_id=target_id, position=position
            ).id
        elif action == "template":
            anchor = request.get("blockID")
            page_id = page_id or editor.today(day).id
            inside = anchor is not None and request.get("suffix") == "inside"
            focus = insert_template(
                editor, page_id, _required(request, "text"), anchor_id=anchor, inside=inside
            ).id
        elif action == "append":
            text = request.get("text")
            if text is None or not text and request.get("blockID") is None:
                raise RequestError("missing_text")
            if page_id is None:
                focus = editor.capture_today(text, day=day).id
                page_id = editor.today(day).id
            else:
                focus = editor.append_block(page_id, text, parent_id=request.get("blockID")).id
        else:
            page_id = _required(request, "pageID")
            block_id = _required(request, "blockID")
            if action == "split":
                left, right = request.get("text"), request.get("suffix")
                if left is None or right is None:
                    raise RequestError("missing_split_text")
                focus = editor.split_block(
                    page_id, block_id, len(left), edited_text=left + right
                ).id
            elif action == "indent":
                editor.indent(page_id, block_id)
            elif action == "outdent":
                editor.outdent(page_id, block_id)
            elif action in {"collapse", "expand"}:
                editor.set_collapsed(page_id, block_id, action == "collapse")
            elif action == "merge":
                editor.merge_next(page_id, block_id)
            elif action == "join":
                focus = editor.join_above(
                    page_id, block_id, _required(request, "suffix"), edited_text=request.get("text")
                ).id
            elif action == "delete":
                editor.delete_block(page_id, block_id)
            elif action == "move":
                editor.move(page_id, block_id, after_id=_required(request, "suffix"))
            elif action == "question-details":
                _save_question(project, editor, page_id, block_id, _required(request, "text"), change_id)
                editor = OutlineEditor(project)
            elif action == "link-new-page":
                link_new_page(editor, page_id, block_id, _required(request, "text"), _required(request, "suffix"))
            elif action == "edit":
                text = request.get("text")
                if text is None:
                    raise RequestError("missing_text")
                editor.edit_text(page_id, block_id, text)
            else:
                editor.promote_question(page_id, block_id)
    else:
        raise RequestError("unknown_action")
    page = editor.page(page_id) if page_id else None
    local_links = NotebookLinks(editor.snapshot)
    blocks = []
    references = []
    is_today = page is None or page.title == today_title(day)
    # Today counts the open claims of the whole notebook. Another page needs its own only, and a list needs none.
    labelled = owner is not None and action not in _LISTS
    claims = _standings(project, owner, editor.snapshot, None if is_today else page_id) if labelled else None
    standings = {claim.block_id: claim for claim in claims or ()}
    if page is not None:
        references = _linked_from(local_links, page.id)
        budget = _LINK_BYTES
        for block, macros in zip(page.blocks, macros_before(block.text for block in page.blocks), strict=True):
            data = block_metadata(block)
            question = data.get("question")
            details = None
            if isinstance(question, dict):
                details = {key: question.get(key, []) for key in sorted(_QUESTION_FIELDS)}
                details["author"] = question.get("author")
                details["status"] = question.get("status", "open")
            links = _shown_links(local_links, block.id) if budget > 0 else []
            budget -= sum(len(link["label"].encode("utf-8", "surrogatepass")) + 200 for link in links)
            blocks.append(
                {
                    "links": links,
                    "parts": parts_wire(block.text),
                    "macros": macros or None,
                    "id": block.id,
                    "text": block.text,
                    "referenceCount": len(_sources(local_links, block.id)),
                    "question": "question" in data,
                    "questionDetails": details,
                    "parentID": data.get("parent_id"),
                    "collapsed": data.get("collapsed", False),
                    "standing": _shown_standing(standings.get(block.id)),
                    **line_wire(block),
                }
            )
    return {
        "projectID": editor.snapshot.project_id,
        "projectTitle": editor.snapshot.title,
        "pages": [{"id": page.id, "title": page.title} | ({} if _has_words(page) else {"empty": True})
                  for page in editor.snapshot.pages],
        "today": is_today,
        "openClaims": sum(claim.needs_work for claim in claims) if is_today and claims is not None else None,
        "claimsUnreadable": labelled and claims is None,
        "revision": editor.snapshot.revision,
        "outcomes": outcomes,
        "pageID": page_id,
        "pageTitle": page.title if page else today_title(day),
        "blocks": blocks,
        "focusBlockID": focus,
        "matches": matches,
        "newPage": new_page,
        "references": references,
        "authorship": page_authors(project, owner, page) if action == "authors" and page and owner else None,
        "templates": [{"id": item.block_id, "name": item.name} for item in templates(local_links)],
    }


def main() -> int:
    offline()
    try:
        if len(sys.argv) != 2:
            raise RequestError("missing_project")
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) > 1048576:
            raise RequestError("request_too_large")
        report = respond(json.loads(raw), Path(sys.argv[1]))
    except (ProjectError, OutlineError) as error:
        report = {"error": str(error.code)}
    except RequestError as error:
        report = {"error": str(error)}
    except (ValueError, RecursionError):
        report = {"error": "invalid_request"}
    print(json.dumps(report, separators=(",", ":")))
    return int("error" in report)


if __name__ == "__main__":
    raise SystemExit(main())
