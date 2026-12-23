"""Explicit, checkpoint-specific sharing. No history tool is available to the host."""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager

from pydantic import Field

from . import catalog, evidence, memory
from .pairing import Event, Id, Sha
from .state import Session
from .storage import Closed, canonical, exclusive, key

LIFETIME = 300


class Selection(Closed):
    query: Id
    evaluator: Sha
    epoch: Sha
    budget: int = Field(default=1024, ge=64, le=1536)
    limit: int = Field(default=2, ge=1, le=3)


class Review(Selection):
    event: Event


def _select(session, selection, role):
    head, _ = session.snapshot()
    if head.epoch != selection.epoch:
        raise ValueError("revision_changed")
    result = memory.recall(session.local, selection.query, evaluator=selection.evaluator,
                           role=role, budget=selection.budget, limit=selection.limit)
    if result["status"] != "active":
        raise ValueError("history_disabled")
    return head, result


def _stamp(local, path, database=False):
    # Do not reopen data in the runtime. Pin file identity around the plugin's
    # authorized read, then repeat the same metadata check at step reservation.
    parts = path.split("/")
    if (len(path.encode()) > 512 or any(not part or part.startswith(".") for part in parts)):
        raise ValueError("source_changed")
    mode = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(local.workspace, mode)
    try:
        for part in parts[:-1]:
            child = os.open(part, mode, dir_fd=parent)
            os.close(parent)
            parent = child
        info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("source_changed")
        identity = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        return {"path": path, "fingerprint": key(identity), "database": database}
    finally:
        os.close(parent)


def _guard(local, entry):
    ref = entry["ref"]
    if ref["authority"] == "local_index":
        registry = catalog.index_grant(local, "advisor")
        if not registry or registry["generation"] != ref["generation"]:
            raise ValueError("index_disabled")
        files = [_stamp(local, registry["path"], registry["kind"] == "ledger")]
        name = "index"
    else:
        registry = local.get("evidence")
        source = registry.get("sources", {}).get(ref["source"])
        if not source or source["generation"] != ref["generation"]:
            raise ValueError("evidence_revoked")
        files = [_stamp(local, source["path"])]
        if source.get("result_path"):
            files.append(_stamp(local, source["result_path"]))
        name = "evidence"
    return {"registry": name, "digest": key(registry), "files": files}


def _verified(local, store, included, evaluator):
    entries = {key(memory.fragment(i)): i for i in store.get("items", [])
               if not i["excluded"] and i["evaluator"] == evaluator}
    notes, guards = [], []
    for fingerprint in included:
        entry = entries.get(fingerprint)
        if not entry:
            raise ValueError("history_preview_changed")
        before = _guard(local, entry)
        memory.verify_source(local, entry, "advisor")
        if _guard(local, entry) != before:
            raise ValueError("source_changed")
        guards.append(before)
        notes.append(memory.fragment(entry))
    return notes, guards


def preview(session: Session, selection: Review):
    head, result = _select(session, selection, "advisor")
    active = session.client.companion("status")
    if (active.get("host") == "manager" or not head.generation or active.get("status") != "active"
            or active.get("generation") != head.generation or active.get("position") != head.position
            or head.position is None or selection.event.position <= head.position
            or selection.event.kind not in active["checkpoints"]):
        raise ValueError("checkpoint_not_available")
    event = selection.event.packet(active["thread"])
    local = session.local
    store = local.get("history")
    included = [key(note) for note in result["context"]]
    _, guards = _verified(local, store, included, selection.evaluator)
    prior = store.get("reviews", {}).get(head.scope, {})
    renewal = prior.get("renewal")
    if prior and prior.get("expires", 0) <= int(session.clock()):
        renewal = key(prior)
    binding = {"scope": head.scope, "renewal": renewal, "epoch": head.epoch, "checkpoint": key(event),
               "model": active["model"], "consumer": "advisor", "project": local.project,
               "run": session.client.run, "generation": head.generation, "thread": active["thread"],
               "availability": head.availability, "event_id": event["event_id"], "position": event["position"],
               "boundary": local.boundary, "consent": store.get("consent"),
               "withdrawals": store.get("withdrawals", 0), "seconds": LIFETIME,
               "retention": "delivered_text_may_be_retained",
               "included": included, "guards": guards, "budget_bytes": selection.budget,
               "used_bytes": result["used_bytes"],
               "evaluator": selection.evaluator, "action": result["next_action"]}
    return {"selection": result, "binding": binding, "confirmation": key(binding)}


def permit(session: Session, selection: Review, confirmation: str):
    """Save only fingerprints, never a second copy of the query or notes."""
    with session.local.edit("history") as store:
        review = preview(session, selection)
        if review["confirmation"] != confirmation or not review["binding"]["included"]:
            raise ValueError("history_preview_changed")
        binding = review["binding"]
        if not binding["consent"]:
            raise ValueError("history_reconfirm_roles")
        now = int(session.clock())
        reviews = store["reviews"] = {k: v for k, v in store.get("reviews", {}).items()
                                      if v.get("expires", 0) > now or k == binding["scope"]}
        grant = reviews.get(binding["scope"])
        if not grant or grant.get("confirmation") != confirmation:
            grant = binding | {"at": now, "expires": now + LIFETIME, "confirmation": confirmation}
            if len(reviews) >= 64 and binding["scope"] not in reviews:
                raise ValueError("history_full")
            reviews[binding["scope"]] = grant
        if not grant["at"] <= now < grant["expires"]:
            raise ValueError("history_preview_expired")
        return {"confirmation": confirmation, "checkpoint": binding["checkpoint"], "expires": grant["expires"]}


def withdraw(session: Session):
    # Withdrawal must also work while the runtime is offline or the pair revoked.
    with session.local.edit("history") as store:
        for scope, grant in list(store.get("reviews", {}).items()):
            if grant.get("run") == session.client.run:
                del store["reviews"][scope]
        # Invalidate a pending confirmation as well as queued work in this scope.
        store["withdrawals"] = store.get("withdrawals", 0) + 1
    return {"status": "withdrawn"}


@contextmanager
def for_checkpoint(session: Session, event: dict):
    """Send a short-lived pointer. The queue never receives a note or evidence path."""
    local = session.local
    pointer = None
    with exclusive(local.root, "history"):
        head, _ = session.snapshot()
        store = local.get("history")
        grant = store.get("reviews", {}).get(head.scope)
        now = int(session.clock())
        if (grant and grant.get("at", now) <= now < grant.get("expires", 0)
                and grant["epoch"] == head.epoch and grant["checkpoint"] == key(event)
                and grant["consent"] == store.get("consent")
                and grant.get("withdrawals", 0) == store.get("withdrawals", 0)
                and grant["boundary"] == local.boundary
                and store.get("active") and "advisor" in store["roles"]):
            notes, guards = _verified(local, store, grant["included"], grant["evaluator"])
            if guards != grant["guards"]:
                raise ValueError("source_changed")
            if len(canonical(notes)) != grant["used_bytes"] or grant["used_bytes"] > grant["budget_bytes"]:
                raise ValueError("history_budget_invalid")
            pointer = {"token": key(grant), "project": local.project, "expires": grant["expires"]}
    yield pointer


def deliver(session: Session, pointer: dict | None, event: dict):
    """Re-verify a queued review-context pointer at delivery time.

    Withdrawal, revocation, pause, expiry, or source tampering between retrieval
    and delivery MUST prevent delivery.
    """
    local = session.local
    if not isinstance(pointer, dict) or set(pointer) != {"token", "project", "expires"}:
        raise ValueError("history_unavailable")
    if pointer["project"] != local.project:
        raise ValueError("history_unavailable")
    with exclusive(local.root, "history"):
        head, _ = session.snapshot()
        store = local.get("history")
        grant = store.get("reviews", {}).get(head.scope)
        now = int(session.clock())
        if (not grant or not grant.get("at", now) <= now < grant.get("expires", 0)
                or pointer["expires"] != grant["expires"] or pointer["token"] != key(grant)
                or grant["epoch"] != head.epoch or grant["checkpoint"] != key(event)
                or grant["consent"] != store.get("consent")
                or grant.get("withdrawals", 0) != store.get("withdrawals", 0)
                or grant["boundary"] != local.boundary
                or not store.get("active") or "advisor" not in store["roles"]):
            raise ValueError("history_unavailable")
        notes, guards = _verified(local, store, grant["included"], grant["evaluator"])
        if guards != grant["guards"]:
            raise ValueError("source_changed")
        if len(canonical(notes)) != grant["used_bytes"] or grant["used_bytes"] > grant["budget_bytes"]:
            raise ValueError("history_budget_invalid")
        return notes


def plugin(session: Session, selection: Selection):
    """Use a bounded selection in the enabled local comparison. Never start an experiment."""
    from synth_code_plugins.hillclimb.comparison import guide

    pack = catalog.project_pack(session.local, "hillclimb")
    if not pack["ready"]:
        raise ValueError("hillclimb_disabled")
    head, result = _select(session, selection, "plugin")
    _, data = session.snapshot()
    current = data.get("selected", {})
    if current.get("epoch") != head.epoch:
        raise ValueError("selection_changed")
    pair = evidence.open_ref(session.local, current["ref"]).get("comparison")
    if not pair or pair["evaluator"] != selection.evaluator:
        raise ValueError("evaluator_mismatch")
    decision = guide(pair, result["context"])
    if catalog.project_pack(session.local, "hillclimb") != pack:
        raise ValueError("hillclimb_disabled")
    if session.snapshot()[0] != head or _select(session, selection, "plugin")[1] != result:
        raise ValueError("selection_changed")
    return {"selection": result, "recommendation": decision, "ref": current["ref"]}
