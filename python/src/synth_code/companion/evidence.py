"""Stable references and permission-checked projections shared by all displays."""
from __future__ import annotations

import secrets

from . import catalog, decision_outcomes, preferences, study
from .state import Session
from .storage import Local, decode, digest, key


def _comparison(local: Local, source: dict):
    from synth_code_plugins.hillclimb.comparison import Pair, from_held_out
    from synth_code_plugins.hillclimb.local_index import snapshot

    pair_bytes, identity = snapshot(local.workspace, source["path"], limit=131072)
    if list(identity) != source["identity"] or digest(pair_bytes) != source["sha256"]:
        raise ValueError("source_changed")
    pair = Pair.model_validate(decode(pair_bytes))
    if source["effect"] is None:
        return pair.compare() | {"proof": "local_evidence"}
    # The grant's creator verifies the native owner chain. Readback in a new
    # session can verify the retained bytes without reusing launch authority.
    raw, result_identity = snapshot(local.workspace, source["result_path"], limit=2**21)
    if (list(result_identity) != source["result_identity"]
            or digest(raw) != source["result_sha256"]):
        raise ValueError("source_changed")
    return from_held_out(decode(raw), pair) | {"proof": "paired_export", "launch": source["launch"]}


def register_pair(local: Local, path: str, *, effect=None, result_path=None, share=False):
    """Owner operation. Optional export provenance is verified, never inferred."""
    from synth_code_plugins.hillclimb.comparison import Pair, approved_launch
    from synth_code_plugins.hillclimb.local_index import snapshot

    if type(share) is not bool or (effect is None) != (result_path is None):
        raise ValueError("incomplete_evidence")
    if not path.endswith(".json"):
        raise ValueError("comparison_document_required")
    data, identity = snapshot(local.workspace, path, limit=131072)
    pair = Pair.model_validate(decode(data))
    source = {"project": local.project, "path": path, "identity": list(identity),
              "sha256": digest(data), "effect": effect, "share": share,
              "origin": local.client.run}
    if effect is not None:
        if not catalog.project_pack(local, "hillclimb")["ready"]:
            raise ValueError("hillclimb_disabled")
        raw, result_identity = snapshot(local.workspace, result_path, limit=2**21)
        launch = approved_launch(local.client, effect, pair)
        source.update(result_path=result_path, result_identity=list(result_identity),
                      result_sha256=digest(raw), launch=launch)
    comparison = _comparison(local, source)
    with local.edit("evidence") as store:
        sources = store.setdefault("sources", {})
        locator = key(source)
        if locator not in sources:
            if len(sources) >= 64:
                raise ValueError("evidence_limit")
            sources[locator] = source | {"generation": secrets.token_hex(16)}
        ref = {"authority": "comparison", "project": local.project,
               "generation": sources[locator]["generation"], "source": locator,
               "producer": pair.producer, "item": comparison["candidate"],
               "revision": comparison["revision"], "sha256": source["sha256"]}
    return {"ref": ref, "comparison": comparison}


def revoke(local, ref):
    if ref.get("authority") != "comparison" or ref.get("project") != local.project:
        raise ValueError("reference_out_of_scope")
    with local.edit("evidence") as store:
        sources = store.get("sources", {})
        source = sources.get(ref["source"])
        if source is not None and source["generation"] != ref["generation"]:
            raise ValueError("source_changed")
        sources.pop(ref["source"], None)
    with local.edit("history") as history:
        history.pop("reviews", None)
        history["items"] = [i for i in history.get("items", []) if i["ref"] != ref]
    return {"status": "revoked"}


def open_ref(local: Local, ref: dict, role="owner") -> dict:
    if not isinstance(ref, dict) or ref.get("project") != local.project:
        raise ValueError("reference_out_of_scope")
    if ref.get("authority") == "local_index":
        return catalog.index(local, role).open(ref)
    if ref.get("authority") != "comparison" or not isinstance(ref.get("source"), str):
        raise ValueError("unsupported_reference")
    if set(ref) != {"authority", "project", "generation", "source", "producer", "item", "revision", "sha256"}:
        raise ValueError("unsupported_reference")
    source = local.get("evidence").get("sources", {}).get(ref["source"])
    if (not source or source.get("generation") != ref.get("generation")
            or (role != "owner" and (not source["share"] or source["origin"] != local.client.run))):
        raise ValueError("evidence_revoked")
    comparison = _comparison(local, source)
    if (ref.get("revision") != comparison["revision"] or ref.get("sha256") != source["sha256"]
            or ref.get("producer") != comparison["producer"] or ref.get("item") != comparison["candidate"]):
        raise ValueError("source_changed")
    if local.get("evidence").get("sources", {}).get(ref["source"]) != source:
        raise ValueError("evidence_revoked")
    return {"ref": ref, "comparison": comparison}


def show(session: Session, ref: dict, *, query=None, role="owner", expected=None, peer=None, limit=10):
    if peer is not None and (peer == ref or query is None):
        raise ValueError("distinct_hits_required")
    scope = session.snapshot()[0]

    def select(data, head, now):
        if role != "owner" and data.get("focus"):
            raise ValueError("human_focus")
        content = open_ref(session.local, ref, role)
        if query is not None:
            if ref["authority"] != "local_index":
                raise ValueError("index_reference_required")
            matches = catalog.index(session.local, role).search(query, limit=limit)
            for target in (ref, peer):
                if target and not any(hit["ref"] == target for hit in matches):
                    raise ValueError("hit_not_in_result")
            if peer is not None:
                content["peer"] = open_ref(session.local, peer, role)
            # Query text belongs only to the caller, including when Codex and the
            # owner share a selected reference on the same evidence surface.
            data.setdefault("search_by_role", {})[role] = {
                "query": query, "ref": ref, "peer": peer, "epoch": head.epoch, "limit": limit,
            }
        if data.get("selected", {}).get("ref") != ref:
            data.pop("case", None)
        data["selected"] = {"ref": ref, "epoch": head.epoch, "channel": "evidence"}
        if peer:
            data["selected"]["peer"] = peer
        data.pop("last_search", None)
        return content | {"epoch": head.epoch}

    shown = session.apply(select, expected=expected if expected is not None else scope.epoch)
    if role == "owner" and study.enabled(session.local):
        decision_outcomes.opened(session.local, shown["epoch"], ref, int(session.clock()))
    return shown


def return_to_results(session: Session, role="owner"):
    head, data = session.snapshot()
    recent = data.get("search_by_role", {}).get(role)
    if not recent:
        raise ValueError("no_search")
    if recent["epoch"] != head.epoch:
        raise ValueError("revision_changed")
    ref, query, peer = recent["ref"], recent["query"], recent["peer"]
    open_ref(session.local, ref, role)
    hits = catalog.index(session.local, role).search(query, limit=recent["limit"])
    for target in (ref, peer):
        if target and not any(item["ref"] == target for item in hits):
            raise ValueError("result_changed")
    if peer:
        open_ref(session.local, peer, role)
    check, state = session.snapshot()
    if check.epoch != head.epoch or state.get("search_by_role", {}).get(role) != recent:
        raise ValueError("result_changed")
    return {"query": query, "selected": ref, "peer": peer, "hits": hits,
            "epoch": head.epoch, "limit": recent["limit"]}


def decision(session: Session, ref: dict, action: str, reason: str):
    content = open_ref(session.local, ref)
    if "comparison" not in content:
        raise ValueError("comparison_required")
    from synth_code_plugins.hillclimb.comparison import decide

    result = decide(content["comparison"], action, reason)
    measured = study.enabled(session.local)
    shown = preferences.panel_style(preferences.current(session)["effective"]) if measured else None
    seen = decision_outcomes.openings(session.local) if measured else ()
    outcome = None

    def record(data, head, now):
        nonlocal outcome
        if data.get("selected", {}).get("ref") != ref or data["selected"]["epoch"] != head.epoch:
            raise ValueError("revision_changed")
        current = data.setdefault("decisions", {})
        existing = current.get(key(ref))
        if existing and existing["id"] != result["id"]:
            raise ValueError("decision_conflict")
        # A repeat keeps the date of the first.
        current.setdefault(key(ref), result | {"ref": ref, "decided_at": now})
        if shown is not None:
            outcome = decision_outcomes.observe(data, head.epoch, now, content, result, shown, seen)
        return current[key(ref)]

    recorded = session.apply(record)
    if outcome is not None:
        decision_outcomes.record(session.local, outcome)
    return recorded
