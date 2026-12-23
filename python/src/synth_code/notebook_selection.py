"""Resolve one chosen selection to its exact current text, and refuse a stale one."""

from __future__ import annotations

import hashlib
import json

from . import notebook_access as access
from . import notebook_experiment as experiment
from . import notebook_threads as threads
from . import notebook_views_state as views_state
from .notebook_policy import _read_input

__all__ = (
    "LOCAL_AGENT", "AgentError", "canonical_json", "digest", "find_turn", "lookup_grant",
    "resolve_selection", "text_input", "thread_frame",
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
    return threads.handle(project, owner, "get", {"thread_id": thread_id})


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
        fields = (
            "run_id",
            "protocol",
            "slice",
            "comparison_status",
            "mean_delta",
            "standard_error",
            "reported_ci",
            "denominator",
            "complete_pairs",
            "rollouts_completed",
        )
        summary = {key: trial[key] for key in fields if key in trial}
        focus = experiment.selected_pair(trial, filters.get("pair"))
        summary["rows"] = [
            {
                key: {field: value[field] for field in ("score", "status") if field in value}
                if isinstance(value, dict)
                else value
                for key, value in row.items()
                if key in ("world", "seed", "baseline", "candidate", "delta")
            }
            for row in ([focus] if focus else trial.get("rows", []))
        ]
        if "source_digest" in filters and filters["source_digest"] != trial["source_digest"]:
            raise AgentError("stale_selection")
        selection["filters"] = {"source_digest": trial["source_digest"], "run_id": trial["run_id"]}
        if focus:
            selection["filters"]["pair"] = str(focus["seed"])
        selection["excerpt"] = text_input(canonical_json(summary))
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
