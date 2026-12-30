"""Resolve one chosen selection to its exact current text, and refuse a stale one."""

from __future__ import annotations

import hashlib
import json

from . import notebook_access as access
from . import notebook_connection as connections
from . import notebook_experiment as experiment
from . import notebook_theory as theory
from . import notebook_threads as threads
from . import notebook_views_state as views_state
from .limits import LIMITS
from .notebook_policy import _read_input
from .notebook_theory_ask import resolve_check, resolve_witness

__all__ = (
    "LOCAL_AGENT", "AgentError", "canonical_json", "digest", "find_turn", "handoff_locator", "lookup_grant", "offered_share",
    "quoted", "resolve_selection", "text_input", "thread_frame",
)

LOCAL_AGENT = "local-researcher"


class AgentError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def canonical_json(value) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def digest(value) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def text_input(value, maximum=16000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\0" in value:
        raise AgentError("invalid_agent_input")
    return value


def thread_frame(project, owner, thread_id):
    frame = threads.handle(project, owner, "get", {"thread_id": thread_id})
    if frame["thread"].get("reviewed_question"):
        raise AgentError("restricted_thread")
    return frame


def find_turn(frame, turn_id):
    for item in frame["turns"]:
        if item["id"] == turn_id:
            return item
    raise AgentError("unknown_turn")


def _range(complete: str, params: dict) -> dict:
    excerpt = text_input(params["excerpt"])
    start = params.get("start", complete.find(excerpt))
    if type(start) is not int or start < 0 or not complete.startswith(excerpt, start):
        raise AgentError("stale_selection")
    if "start" not in params and complete.find(excerpt, start + 1) != -1:
        raise AgentError("ambiguous_selection")
    return {"excerpt": excerpt, "start": start, "end": start + len(excerpt)}


def _of_check(resolve, project, owner, named, file: str, declaration: str | None) -> dict:
    """What NAMED points to in a stored check, read again by RESOLVE."""
    if not isinstance(named, dict) or not isinstance(named.get("receipt_id"), str):
        raise AgentError("invalid_filters")
    try:
        record = theory.stored_check(project, owner, named["receipt_id"])
        return resolve(project, record, named, file=file, declaration=declaration)
    except theory.TheoryError as exc:
        raise AgentError("stale_check") from exc


def quoted(selection: dict) -> str:
    """The selected text as an agent reads it, with what the researcher asks about from its check: an error, or
    the statement that a witness must prove."""
    filters = (selection.get("filters") or {}) if selection["kind"] == "theorem" else {}
    text = selection["excerpt"]
    if check := filters.get("check"):
        text += f"\n\nLean's error for this source:\n{check['text']}"
    if witness := filters.get("witness"):
        text += (
            "\n\nA witness that the assumptions of this theorem can hold together is another theorem, "
            f"which states exactly:\n{witness['text']}"
        )
    return text


def _trial_row(row: dict) -> dict:
    return {
        key: {field: value[field] for field in ("score", "status") if field in value}
        if isinstance(value, dict)
        else value
        for key, value in row.items()
        if key in ("world", "seed", "baseline", "candidate", "delta")
    }


def _trial_context(trial: dict, filters: dict) -> dict:
    """Derive the selection from the pinned source, never from a client-provided excerpt."""
    sha = trial["source_digest"]
    if filters.get("source_digest", sha) != sha:
        raise AgentError("stale_selection")
    locator = {"source_digest": sha, "run_id": trial["run_id"]}
    rows = trial.get("rows", [])
    directions = None
    if trial.get("comparison_status") == "paired" and rows and len(rows) == trial.get("denominator"):
        # Counts and uncertainty describe the same population, even for a single selected loss.
        directions = {
            "losses": sum(row["delta"] < 0 for row in rows),
            "ties": sum(row["delta"] == 0 for row in rows),
            "gains": sum(row["delta"] > 0 for row in rows),
        }
    if "row_indices" in filters:
        indices = filters["row_indices"]
        if (
            "source_digest" not in filters or filters.get("pair") is not None
            or not isinstance(indices, list) or not 0 < len(indices) <= len(rows)
            or not all(type(index) is int and 0 <= index < len(rows) for index in indices)
            or len(set(indices)) != len(indices)
        ):
            raise AgentError("invalid_filters")
        locator["row_indices"] = indices
        rows = [rows[index] for index in indices]
    elif focus := experiment.selected_pair(trial, filters.get("pair")):
        locator["pair"] = str(focus["seed"])
        rows = [focus]

    fields = (
        "run_id", "trial_id", "objective", "protocol", "slice", "comparison_status", "mean_delta",
        "baseline_policy_revision", "policy_revision", "evaluator_revision", "notice",
        "standard_error", "reported_ci", "paired_interval", "denominator", "complete_pairs", "rollouts_completed",
    )
    summary = {key: trial[key] for key in fields if key in trial}
    if directions is not None:
        summary["directions"] = directions
    summary["rows"] = [_trial_row(row) for row in rows[:LIMITS.notebook_experiment_context_rows]]
    if len(rows) > len(summary["rows"]) or "row_indices" in locator or "pair" in locator:
        summary["selected_rows"] = len(rows)
        summary["omitted_rows"] = len(rows) - len(summary["rows"])
        summary["statistics_scope"] = "full comparison"
    return {"filters": locator, "excerpt": text_input(canonical_json(summary))}


def resolve_selection(project, owner, snapshot, params) -> dict | None:
    if params is None:
        return None
    if (
        not isinstance(params, dict)
        or params.get("revision", snapshot.revision) != snapshot.revision
    ):
        raise AgentError("stale_selection")
    kind = params["kind"]
    target = text_input(params["target_id"], 1024)
    filters = params.get("filters", {})
    if not isinstance(filters, dict):
        raise AgentError("invalid_filters")
    selection = {"kind": kind, "target_id": target, "revision": snapshot.revision}
    if kind == "block" and ("lookup_grant" in filters or "query" in filters):
        grant = text_input(filters.get("lookup_grant"), 128)
        query = text_input(filters.get("query"), 512)
        hits = access.handle(
            project,
            owner,
            "agent/search",
            {
                "agent_id": LOCAL_AGENT,
                "grant_id": grant,
                "query": query,
                "revision": snapshot.revision,
            },
        )["hits"]
        hit = next((row for row in hits if row["target"] == target), None)
        if not hit or hit["truncated"]:
            raise AgentError("search_target_unavailable")
        selection.update(_range(hit["text"], params))
        selection["filters"] = {"lookup_grant": grant, "query": query}
    elif kind == "block":
        block = next((b for p in snapshot.pages for b in p.blocks if b.id == target), None)
        if block is None:
            raise AgentError("missing_block")
        selection.update(_range(block.text, params))
    elif kind in ("source", "theorem"):
        if any(part.startswith(".") for part in target.split("/")):
            raise AgentError("private_source")
        data = _read_input(project.root, target)
        selection.update(_range(data.decode("utf-8"), params))
        sha256 = hashlib.sha256(data).hexdigest()
        if "sha256" in filters and filters["sha256"] != sha256:
            raise AgentError("stale_selection")
        selection["filters"] = {"sha256": sha256}
        if kind == "theorem":
            if "declaration" in filters:
                selection["filters"]["declaration"] = text_input(filters["declaration"], 512)
            if "line" in filters and filters["line"] is not None:
                if type(filters["line"]) is not int or filters["line"] < 1:
                    raise AgentError("invalid_filters")
                selection["filters"]["line"] = filters["line"]
            if "axioms" in filters and filters["axioms"] is not None:
                if not isinstance(filters["axioms"], list) or len(filters["axioms"]) > 64:
                    raise AgentError("invalid_filters")
                selection["filters"]["axioms"] = [text_input(item, 256) for item in filters["axioms"]]
            if "obligations" in filters and filters["obligations"] is not None:
                val = filters["obligations"]
                if not isinstance(val, str) or len(val) > 4000 or "\0" in val:
                    raise AgentError("invalid_filters")
                selection["filters"]["obligations"] = val
            if filters.get("check") is not None:
                selection["filters"]["check"] = _of_check(
                    resolve_check, project, owner, filters["check"], target, selection["filters"].get("declaration")
                )
            if filters.get("witness") is not None:
                selection["filters"]["witness"] = _of_check(
                    resolve_witness, project, owner, filters["witness"], target, selection["filters"].get("declaration")
                )
    elif kind == "scratch":
        scratch = access.handle(project, owner, "scratch/read", {"scratch_id": target})
        if filters.get("revision") != scratch["revision"]:
            raise AgentError("stale_scratchpad")
        content = "\n".join(
            f"[{block.get('kind', 'note')}] {block['text']}" for block in scratch["blocks"]
        )
        selection["excerpt"] = text_input(content)
        selection["filters"] = {"revision": scratch["revision"]}
    elif kind == "thread":
        turn_id = text_input(filters.get("turn_id"), 128)
        item = find_turn(thread_frame(project, owner, target), turn_id)
        if item["state"] != "completed":
            raise AgentError("missing_answer")
        if lookup_grant(item.get("selection")):
            # A new quote must never detach an answer from its retrieval authority.
            raise AgentError("restricted_reply")
        selection.update(_range(item["answer"], params))
        selection["filters"] = {"turn_id": turn_id}
    elif kind == "trial":
        trial = experiment.handle(project, owner, "compare", {"source_path": target})
        selection.update(_trial_context(trial, filters))
    elif kind == "plot":
        query = {key: filters[key] for key in ("row_ids", "x_min", "x_max") if key in filters}
        points = experiment.handle(project, owner, "plot_select", {"action_id": target, **query})
        if points["stale"] or (
            "output_digest" in filters and filters["output_digest"] != points["output_digest"]
        ):
            raise AgentError("stale_plot")
        selection["filters"] = {**query, "output_digest": points["output_digest"]}
        selection["excerpt"] = text_input(
            canonical_json({"rows": points["rows"], "x_min": points["x_min"], "x_max": points["x_max"]})
        )
    elif kind == "view":
        current = views_state.context_selection(project, owner, snapshot, target)
        if filters and filters != current["filters"]:
            raise AgentError("stale_selection")
        selection.update(current)
    else:
        raise AgentError("invalid_selection_kind")
    return selection


def lookup_grant(selection) -> str | None:
    if not selection or selection.get("kind") != "block":
        return None
    filters = selection.get("filters") or {}
    return filters.get("lookup_grant") if isinstance(filters, dict) else None


def handoff_locator(snapshot, selection: dict) -> tuple[dict, str]:
    kind, target, filters = selection["kind"], selection["target_id"], selection.get("filters") or {}
    excerpt_sha = hashlib.sha256(selection["excerpt"].encode("utf-8")).hexdigest()
    base = {"kind": kind, "target_id": target, "revision": snapshot.revision}
    if kind == "block":
        loc: dict = {**base, "start": selection["start"], "end": selection["end"], "excerpt_sha256": excerpt_sha}
        if lookup := lookup_grant(selection):
            loc["lookup_grant"] = lookup
        elif page := next((p for p in snapshot.pages if any(b.id == target for b in p.blocks)), None):
            loc["page_id"] = page.id
        return loc, excerpt_sha
    if kind in ("source", "theorem"):
        sha = filters["sha256"]
        loc = {**base, "path": target, "sha256": sha, "start": selection["start"], "end": selection["end"]}
        if kind == "theorem" and "declaration" in filters:
            loc["declaration"] = filters["declaration"]
        return loc, sha
    if kind == "evidence":
        sha = filters["source_digest"]
        return {**base, "path": target, "sha256": sha, "pin_revision": filters["pin_revision"],
                "status": filters["status"], "excerpt_sha256": excerpt_sha}, sha
    if kind == "trial":
        sha = filters["source_digest"]
        loc = {**base, "path": target, "run_id": filters.get("run_id"), "sha256": sha}
        if "pair" in filters:
            loc["pair"] = filters["pair"]
        elif "row_indices" in filters:
            loc["row_indices"] = filters["row_indices"]
        return loc, sha
    if kind == "plot":
        sha = filters["output_digest"]
        return {**base, "action_id": target, "sha256": sha, **{k: filters[k] for k in ("row_ids", "x_min", "x_max") if k in filters}}, sha
    if kind == "scratch":
        sha = filters["revision"]
        return {**base, "scratch_id": target, "scratch_revision": sha, "sha256": sha}, sha
    if kind == "thread":
        return {**base, "thread_id": target, "turn_id": filters["turn_id"], "start": selection["start"], "end": selection["end"], "sha256": excerpt_sha}, excerpt_sha
    if kind == "view":
        return {**base, **filters, "sha256": excerpt_sha}, excerpt_sha
    raise AgentError("invalid_selection_kind")


def offered_share(selection: dict) -> dict[str, object] | None:
    """A note or a view can be shared with a run. A file, a trial or a private lookup cannot."""
    if lookup_grant(selection):
        return None
    match selection["kind"]:
        case "block":
            return connections.Share(connections.ShareKind.BLOCK, (selection["target_id"],)).wire()
        case "view":
            return connections.Share(connections.ShareKind.VIEW, (selection["target_id"],)).wire()
        case _:
            return None
