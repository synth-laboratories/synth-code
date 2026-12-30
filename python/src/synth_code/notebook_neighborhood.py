"""Owner notebook projection and grant-scoped one-hop reads. See SUB-1953."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import notebook_graph_assertions as assertions
from . import notebook_graph_delta as delta
from . import notebook_keep_question as keeps
from . import notebook_mcp as mcp
from .limits_python import LIMITS as PY_LIMITS
from .notebook_evidence import EvidenceStore, claim_digest
from .notebook_graph_store import load_committed_state
from .notebook_links import NotebookLinks
from .notebook_local_store import INDEX_FILE
from .notebook_outline import block_metadata
from .notebook_project import Block, NotebookProject, ProjectSnapshot, _revision_name

__all__ = ("NeighborhoodIndexError", "handle", "search_hit_ids")


class NeighborhoodIndexError(ValueError):
    """Fail-closed error raised when the persistent neighborhood SQLite index is unavailable."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

_SCHEMA = (
    delta.PARSE_SCHEMA,
    """CREATE TABLE IF NOT EXISTS neighborhood_meta (
    project TEXT PRIMARY KEY, revision TEXT NOT NULL, generation TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS neighborhood_cache (
    project TEXT PRIMARY KEY, revision TEXT NOT NULL, watermark TEXT NOT NULL,
    source_states TEXT NOT NULL, doc_count INTEGER NOT NULL, fact_count INTEGER NOT NULL
)""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS neighborhood_fts USING fts5(
    project UNINDEXED, id UNINDEXED, title, prose, assumptions, tokenize='unicode61'
)""",
    """CREATE TABLE IF NOT EXISTS neighborhood_edges (
    project TEXT NOT NULL, id TEXT NOT NULL, source TEXT NOT NULL, target TEXT,
    standing TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(project,id)
)""",
    """CREATE TABLE IF NOT EXISTS neighborhood_edge_payloads (
    project TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(project,id)
)""",
    """CREATE INDEX IF NOT EXISTS neighborhood_in ON neighborhood_edges(project,target,id)""",
    """CREATE INDEX IF NOT EXISTS neighborhood_out ON neighborhood_edges(project,source,id)""",
    """CREATE INDEX IF NOT EXISTS neighborhood_state ON neighborhood_edges(project,standing,id)""",
)
_CACHE_TABLES = frozenset({
    "neighborhood_meta",
    "neighborhood_cache",
    "neighborhood_fts",
    "neighborhood_edges",
    "neighborhood_edge_payloads",
})
_MAX_RESULTS = PY_LIMITS.neighborhood_results
_MAX_HOP_DEPTH = PY_LIMITS.neighborhood_hops
_STALE = ("review_required", "missing", "ambiguous", "outside_project", "revision_unavailable", "stale")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _Projection:
    project: str
    revision: str
    documents: dict[str, tuple[str, str, str]]
    facts: dict[str, dict[str, Any]]
    parsed: delta.Sources
    watermark: tuple
    states: dict


def _document(title: str, block: Block) -> tuple[str, str, str]:
    question = block_metadata(block).get("question")
    assumptions = question.get("assumptions", []) if isinstance(question, dict) else []
    return title, block.text, "\n".join(assumptions)


def _project(project: NotebookProject, owner: Path, snapshot: ProjectSnapshot) -> _Projection:
    path = owner / INDEX_FILE
    if path.is_symlink():
        raise ValueError("unsafe_neighborhood_index")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("unsafe_neighborhood_index")
    watermark = delta.watermark(project, owner)
    states = {}
    prior = delta.cached_sources(path, snapshot.project_id)
    parsed: delta.Sources = {}
    links = NotebookLinks(snapshot, parse_sources=frozenset())
    documents = {}
    facts = {}
    claims = {key: claim_digest(block) for key, block in links.blocks.items()}
    for page in snapshot.pages:
        claims[page.id] = _digest([page.id, page.title])
    for key, block in links.blocks.items():
        page = links.pages[links.anchors[key].page_id]
        documents[key] = _document(page.title, block)
        facts.update(delta.source_links(links, key, claims, prior, parsed))

    # File changes can invalidate a pin without changing project.json or the ledger.
    current = delta.current_pins(EvidenceStore(project), snapshot, claims, prior, parsed, states)
    # Passage recovery also reads a historical snapshot outside the evidence ledger.
    revisions = {
        pin.project_revision for pin, _ in current
        if pin.claim_start is not None and pin.claim and pin.project_revision != snapshot.revision
    }
    states = {"files": states, "history": _history_states(project, revisions)}
    by_revision = {}
    for pin, status in current:
        fact = {
            "kind": "evidence",
            "source": pin.block_id,
            "target": pin.evidence_id,
            "standing": status.value,
            "source_revision": pin.project_revision,
            "target_revision": pin.revision,
            "selector": pin.locator,
            "author": pin.author,
            "reason": pin.review,
            "relation": pin.relation,
            "source_path": pin.source_path,
            "source_digest": pin.source_digest,
            "inputs": list(map(list, pin.inputs)),
            "run_id": pin.run_id,
            "trial_id": pin.trial_id,
            "claim": pin.claim,
            "claim_start": pin.claim_start,
            "decision": pin.decision,
            "outcome": pin.outcome,
            "evidence_kind": pin.kind,
            **delta.passage(project, snapshot, pin),
        }
        if fact.get("anchor_state") == "reanchored":
            fact["original_source"] = fact["source"]
            fact["source"] = fact["anchor_history"][-1]["block_id"]
        by_revision[pin.revision] = fact
        facts["pin:" + pin.revision] = fact
    with keeps._owner_lock(owner, exclusive=False) as fd:
        store = keeps._read_store(fd, keeps._KEEP_STORE_FILE, keeps.KEEP_RECORD_SCHEMA)
    for record in store["projects"].get(snapshot.project_id, []):
        pin_fact = by_revision.get(record["evidence_revision"])
        if (
            record["withdrawn"]
            or not pin_fact
            or pin_fact.get("original_source", pin_fact["source"]) != record["question_block_id"]
        ):
            continue
        facts[record["keep_id"]] = {
            **pin_fact,
            "kind": "keep",
            "source": record["question_block_id"],
            "target": record["keep_id"],
            "evidence_id": record["evidence_id"],
            "reason": record["reason"],
            "author": record["author"],
            "open_check": record["open_check"],
            "tested_assumptions": record["tested_assumptions"],
            "verdict": record["verdict"],
        }

    graph = load_committed_state(project)
    for edge in assertions.decorate(snapshot, graph):
        facts["graph:" + edge["id"]] = {
            "kind": "graph",
            "source": edge["source"],
            "target": edge["target"],
            "standing": "committed",
            "relation": edge["kind"],
            "source_revision": graph["head_commit"],
            "target_revision": graph["head_commit"],
            "reason": None,
            "author": None,
            **{
                key: edge[key]
                for key in (
                    "anchor_history",
                    "selector",
                    "source_revision",
                    "target_revision",
                    "author",
                    "reason",
                    "standing",
                    "inputs",
                    "project_revision",
                )
                if key in edge
            },
        }
    return _Projection(snapshot.project_id, snapshot.revision, documents, facts, parsed, watermark, states)


def _encode_watermark(value: tuple) -> str:
    return json.dumps(value, separators=(",", ":"))


def _encode_states(states: dict[str, Any]) -> str:
    return json.dumps(states, sort_keys=True, separators=(",", ":"))


def _history_states(project: NotebookProject, revisions: set[str]) -> dict[str, list[int] | None]:
    history = {}
    for revision in revisions:
        try:
            info = (project._directory / _revision_name(revision)).lstat()
        except FileNotFoundError:
            history[revision] = None
        else:
            history[revision] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return history


def _states_fresh(project: NotebookProject, saved_states: dict[str, Any]) -> bool:
    files, history = saved_states.get("files"), saved_states.get("history")
    if not isinstance(files, dict) or not isinstance(history, dict):
        return False
    if history != _history_states(project, set(history)):
        return False
    if not files:
        return True
    store = EvidenceStore(project)
    for name, expected in files.items():
        current = delta.source_state(store, name)
        if current != (tuple(expected) if expected is not None else None):
            return False
    return True


def _select_cached(
    db: sqlite3.Connection, snapshot: ProjectSnapshot, action: str, term: str, limit: int
) -> list[dict[str, Any]]:
    project_id = snapshot.project_id
    if action == "search":
        phrase = '"' + term.replace('"', '""') + '"'
        rows = db.execute(
            "SELECT id, title, prose, assumptions FROM neighborhood_fts"
            " WHERE project=? AND neighborhood_fts MATCH ? ORDER BY id LIMIT ?",
            (project_id, phrase, limit),
        )
        # The FTS index selects candidates. Only the current snapshot can supply their content.
        selected = rows.fetchall()
        keys = {row[0] for row in selected}
        documents = {
            block.id: _document(page.title, block)
            for page in snapshot.pages for block in page.blocks if block.id in keys
        }
        if len(keys) != len(selected) or any(documents.get(row[0]) != row[1:] for row in selected):
            raise NeighborhoodIndexError("neighborhood_index_unavailable", "search document mismatch")
        return [
            {"block_id": key, "page_title": documents[key][0], "text": documents[key][1][:PY_LIMITS.neighborhood_preview_chars]}
            for key, *_ in selected
        ]
    if action == "stale":
        rows = db.execute(
            "SELECT e.id, e.digest, e.source, e.target, e.standing, p.payload FROM neighborhood_edges e"
            " LEFT JOIN neighborhood_edge_payloads p ON p.project=e.project AND p.id=e.id"
            " WHERE e.project=? AND e.standing IN (?,?,?,?,?,?) ORDER BY e.id LIMIT ?",
            (project_id, *_STALE, limit),
        )
    elif action == "backlinks":
        rows = db.execute(
            "SELECT e.id, e.digest, e.source, e.target, e.standing, p.payload FROM neighborhood_edges e"
            " LEFT JOIN neighborhood_edge_payloads p ON p.project=e.project AND p.id=e.id"
            " WHERE e.project=? AND e.target=? ORDER BY e.id LIMIT ?",
            (project_id, term, limit),
        )
    else:
        rows = db.execute(
            "SELECT e.id, e.digest, e.source, e.target, e.standing, p.payload FROM neighborhood_edges e"
            " LEFT JOIN neighborhood_edge_payloads p ON p.project=e.project AND p.id=e.id"
            " WHERE e.project=? AND e.source=? ORDER BY e.id LIMIT ?",
            (project_id, term, limit),
        )
    hits = []
    for key, digest, source, target, standing, payload in rows:
        if not isinstance(payload, str) or hashlib.sha256(payload.encode()).hexdigest() != digest:
            raise NeighborhoodIndexError("neighborhood_index_unavailable", "edge payload digest mismatch")
        fact = json.loads(payload)
        if not isinstance(fact, dict) or (fact.get("source"), fact.get("target"), fact.get("standing")) != (
            source, target, standing
        ):
            raise NeighborhoodIndexError("neighborhood_index_unavailable", "edge selection mismatch")
        hits.append({"assertion_id": key, **fact})
    return hits


def _generation(db: sqlite3.Connection, project: str, revision: str, watermark: str, states: str) -> str:
    """Bind the fast path to one complete generation, including the columns used for filtering."""
    checksum = hashlib.sha256()
    checksum.update(json.dumps([project, revision, watermark, states]).encode())
    for query in (
        "SELECT id,title,prose,assumptions FROM neighborhood_fts WHERE project=? ORDER BY id",
        "SELECT id,source,target,standing,digest FROM neighborhood_edges WHERE project=? ORDER BY id",
        "SELECT id,payload FROM neighborhood_edge_payloads WHERE project=? ORDER BY id",
    ):
        checksum.update(b"\n")
        for row in db.execute(query, (project,)):
            checksum.update(json.dumps(row, ensure_ascii=False).encode())
    return checksum.hexdigest()


def _try_cached_query(
    project: NotebookProject,
    owner: Path,
    snapshot: ProjectSnapshot,
    action: str,
    term: str,
    limit: int,
) -> list[dict[str, Any]] | None:
    path = owner / INDEX_FILE
    with keeps._owner_lock(owner, exclusive=False) as directory:
        if path.is_symlink():
            raise ValueError("unsafe_neighborhood_index")
        try:
            fd = os.open(INDEX_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise ValueError("unsafe_neighborhood_index")
            watermark = delta.watermark(project, owner)
            encoded_watermark = _encode_watermark(watermark)
            with closing(sqlite3.connect(path, timeout=PY_LIMITS.neighborhood_lock_seconds)) as db:
                db.execute("PRAGMA query_only=ON")
                # Counts, integrity checks and selection must see the same WAL snapshot.
                db.execute("BEGIN")
                existing_tables = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if not _CACHE_TABLES <= existing_tables:
                    return None
                meta_row = db.execute(
                    "SELECT revision,generation FROM neighborhood_meta WHERE project=?",
                    (snapshot.project_id,),
                ).fetchone()
                if meta_row is None or meta_row[0] != snapshot.revision:
                    return None
                cache_row = db.execute(
                    "SELECT revision, watermark, source_states, doc_count, fact_count"
                    " FROM neighborhood_cache WHERE project=?",
                    (snapshot.project_id,),
                ).fetchone()
                if cache_row is None:
                    return None
                c_rev, c_watermark, c_states_raw, doc_count, fact_count = cache_row
                if c_rev != snapshot.revision or c_watermark != encoded_watermark:
                    return None
                counts = db.execute(
                    "SELECT (SELECT count(*) FROM neighborhood_fts WHERE project=?),"
                    "(SELECT count(*) FROM neighborhood_edges WHERE project=?),"
                    "(SELECT count(*) FROM neighborhood_edge_payloads WHERE project=?)",
                    (snapshot.project_id, snapshot.project_id, snapshot.project_id),
                ).fetchone()
                if counts != (doc_count, fact_count, fact_count):
                    return None
                if meta_row[1] != _generation(db, snapshot.project_id, c_rev, c_watermark, c_states_raw):
                    return None
                saved_states = json.loads(c_states_raw)
                if not isinstance(saved_states, dict) or not _states_fresh(project, saved_states):
                    return None
                hits = _select_cached(db, snapshot, action, term, limit)
            if project.read().revision != snapshot.revision:
                raise ValueError("stale_project_revision")
            if delta.watermark(project, owner) != watermark:
                raise ValueError("stale_notebook_receipts")
            if not _states_fresh(project, saved_states):
                raise ValueError("stale_notebook_inputs")
            return hits
        finally:
            os.close(fd)


def _refresh(db: sqlite3.Connection, view: _Projection) -> None:
    project = view.project
    delta.save_sources(db, project, view.parsed)
    encoded_watermark = _encode_watermark(view.watermark)
    encoded_states = _encode_states(view.states)
    old_docs = {}
    row_ids = {}
    for row_id, key, title, prose, scope in db.execute(
        "SELECT rowid,id,title,prose,assumptions FROM neighborhood_fts WHERE project=?", (project,)
    ):
        if key in row_ids:
            # A duplicated FTS identity cannot be reconciled by one rowid per block.
            db.execute("DELETE FROM neighborhood_fts WHERE project=?", (project,))
            old_docs.clear()
            row_ids.clear()
            break
        old_docs[key] = (title, prose, scope)
        row_ids[key] = row_id
    changed = {key for key in old_docs.keys() | view.documents.keys() if old_docs.get(key) != view.documents.get(key)}
    db.executemany(
        "DELETE FROM neighborhood_fts WHERE rowid=?", ((row_ids[key],) for key in changed if key in old_docs)
    )
    db.executemany(
        "INSERT INTO neighborhood_fts VALUES(?,?,?,?,?)",
        ((project, key, *view.documents[key]) for key in sorted(changed) if key in view.documents),
    )
    prior = {
        key: (source, target, standing, digest)
        for key, source, target, standing, digest in db.execute(
            "SELECT id,source,target,standing,digest FROM neighborhood_edges WHERE project=?", (project,)
        )
    }
    prior_payloads = dict(db.execute(
        "SELECT id,payload FROM neighborhood_edge_payloads WHERE project=?", (project,)
    ))
    removed_edges = prior.keys() - view.facts.keys()
    if removed_edges:
        db.executemany(
            "DELETE FROM neighborhood_edges WHERE project=? AND id=?",
            ((project, key) for key in removed_edges),
        )
    removed_payloads = prior_payloads.keys() - view.facts.keys()
    if removed_payloads:
        db.executemany(
            "DELETE FROM neighborhood_edge_payloads WHERE project=? AND id=?",
            ((project, key) for key in removed_payloads),
        )
    edge_rows: list[tuple[str, str, str, Any, str, str]] = []
    payload_rows: list[tuple[str, str, str]] = []
    for key, fact in view.facts.items():
        encoded_fact = json.dumps(fact, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(encoded_fact.encode()).hexdigest()
        edge = (fact["source"], fact["target"], fact["standing"], digest)
        if prior.get(key) != edge:
            edge_rows.append((project, key, *edge))
        if prior_payloads.get(key) != encoded_fact:
            payload_rows.append((project, key, encoded_fact))
    if edge_rows:
        db.executemany("INSERT OR REPLACE INTO neighborhood_edges VALUES(?,?,?,?,?,?)", edge_rows)
    if payload_rows:
        db.executemany("INSERT OR REPLACE INTO neighborhood_edge_payloads VALUES(?,?,?)", payload_rows)
    generation = _generation(db, project, view.revision, encoded_watermark, encoded_states)
    db.execute("INSERT OR REPLACE INTO neighborhood_meta VALUES(?,?,?)", (project, view.revision, generation))
    db.execute(
        "INSERT OR REPLACE INTO neighborhood_cache VALUES(?,?,?,?,?,?)",
        (project, view.revision, encoded_watermark, encoded_states, len(view.documents), len(view.facts)),
    )


def _select(db: sqlite3.Connection, view: _Projection, action: str, term: str, limit: int) -> list:
    if action == "search":
        phrase = '"' + term.replace('"', '""') + '"'
        rows = db.execute(
            "SELECT id FROM neighborhood_fts WHERE project=? AND neighborhood_fts MATCH ? ORDER BY id LIMIT ?",
            (view.project, phrase, limit),
        )
        return [
            {"block_id": key, "page_title": view.documents[key][0], "text": view.documents[key][1][:PY_LIMITS.neighborhood_preview_chars]}
            for (key,) in rows
        ]
    if action == "stale":
        rows = db.execute(
            "SELECT id FROM neighborhood_edges WHERE project=? AND standing IN (?,?,?,?,?,?) ORDER BY id LIMIT ?",
            (view.project, *_STALE, limit),
        )
    elif action == "backlinks":
        rows = db.execute(
            "SELECT id FROM neighborhood_edges WHERE project=? AND target=? ORDER BY id LIMIT ?",
            (view.project, term, limit),
        )
    else:
        rows = db.execute(
            "SELECT id FROM neighborhood_edges WHERE project=? AND source=? ORDER BY id LIMIT ?",
            (view.project, term, limit),
        )
    return [{"assertion_id": key, **view.facts[key]} for (key,) in rows]


def _query(path: Path | str, view: _Projection, action: str, term: str, limit: int) -> list:
    with closing(sqlite3.connect(path, timeout=PY_LIMITS.neighborhood_lock_seconds)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            db.execute(statement)
        _refresh(db, view)
        return _select(db, view, action, term, limit)


def _validate_view(project: NotebookProject, owner: Path, view: _Projection) -> None:
    if project.read().revision != view.revision:
        raise ValueError("stale_project_revision")
    if view.watermark != delta.watermark(project, owner):
        raise ValueError("stale_notebook_receipts")
    if not _states_fresh(project, view.states):
        raise ValueError("stale_notebook_inputs")


def _cached(project: NotebookProject, owner: Path, view: _Projection, action: str, term: str, limit: int) -> list:
    path = owner / INDEX_FILE
    with keeps._owner_lock(owner, exclusive=True) as directory:
        if path.is_symlink():
            raise ValueError("unsafe_neighborhood_index")
        _validate_view(project, owner, view)
        fd = os.open(INDEX_FILE, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise ValueError("unsafe_neighborhood_index")
            return _query(path, view, action, term, limit)
        finally:
            os.close(fd)


def _agent_outgoing(
    project: NotebookProject,
    owner: Path,
    grant: str,
    agent: str,
    source: str,
    limit: int,
    *,
    hop_depth: int = 1,
) -> dict:
    # Only the block IDs that pass both ends of the grant may affect the result.
    if type(hop_depth) is not int or not 1 <= hop_depth <= _MAX_HOP_DEPTH:
        raise ValueError("invalid_neighborhood_hop_depth")
    scope = mcp.verify_active_grant(project, owner, grant, agent)
    allowed = set(scope["targets"])
    snapshot = project.read()
    origin = mcp.notebook_read_revision(project, grant, agent, source, owner=owner)
    if origin["target_kind"] != "block" or origin["revision"] != snapshot.revision:
        raise ValueError("invalid_neighborhood_source")
    links = NotebookLinks(snapshot)
    hits: list[dict[str, Any]] = []
    visited = {source}
    frontier: list[tuple[str, str | None]] = [(source, origin["digest"])]

    for hop in range(1, hop_depth + 1):
        if not frontier or len(hits) == limit:
            break
        # Re-verify active grant BEFORE expanding, counting, or ranking each hop.
        scope = mcp.verify_active_grant(project, owner, grant, agent)
        allowed = set(scope["targets"])
        next_frontier: list[tuple[str, str | None]] = []
        for curr_source, curr_digest in frontier:
            if curr_source not in allowed:
                continue
            for link in links.links_from(curr_source):
                target = link.target.block_id if link.target else None
                if target is None or target not in allowed:
                    continue
                receipt = mcp.notebook_read_revision(project, grant, agent, target, owner=owner)
                if receipt["target_kind"] != "block" or receipt["revision"] != snapshot.revision:
                    raise ValueError("invalid_neighborhood_target")
                hit: dict[str, Any] = {
                    "source": curr_source,
                    "target": target,
                    "kind": link.kind,
                    "selector": [link.start, link.end],
                    "source_digest": curr_digest,
                    "target_digest": receipt["digest"],
                    "revision": snapshot.revision,
                }
                if hop_depth > 1:
                    hit["hop"] = hop
                hits.append(hit)
                if target not in visited:
                    visited.add(target)
                    next_frontier.append((target, receipt["digest"]))
                if len(hits) == limit:
                    break
            if len(hits) == limit:
                break
        frontier = next_frontier

    mcp.verify_active_grant(project, owner, grant, agent)
    payload: dict[str, Any] = {
        "project_id": snapshot.project_id,
        "revision": snapshot.revision,
        "grant_id": grant,
        "hits": hits,
        "count": len(hits),
    }
    if hop_depth > 1:
        payload["hop_depth"] = hop_depth
    return payload


def _agent_backlinks(
    project: NotebookProject,
    owner: Path,
    grant: str,
    agent: str,
    target: str,
    limit: int,
    *,
    hop_depth: int = 1,
) -> dict:
    if type(hop_depth) is not int or not 1 <= hop_depth <= _MAX_HOP_DEPTH:
        raise ValueError("invalid_neighborhood_hop_depth")
    if hop_depth == 1:
        result = mcp.notebook_backlinks(project, grant, agent, target, owner=owner)
        hits = result["hits"][:limit]
        return {**result, "hits": hits, "count": len(hits)}

    first = mcp.notebook_backlinks(project, grant, agent, target, owner=owner)
    hits: list[dict[str, Any]] = []
    visited = {target}
    frontier: list[str] = []
    for item in first["hits"]:
        if len(hits) == limit:
            break
        hits.append({**item, "hop": 1})
        if item["target"] not in visited:
            visited.add(item["target"])
            frontier.append(item["target"])

    for hop in range(2, hop_depth + 1):
        if not frontier or len(hits) == limit:
            break
        # Re-verify active grant BEFORE expanding, counting, or ranking each hop.
        mcp.verify_active_grant(project, owner, grant, agent)
        next_frontier: list[str] = []
        for curr in frontier:
            sub = mcp.notebook_backlinks(project, grant, agent, curr, owner=owner)
            for item in sub["hits"]:
                if len(hits) == limit:
                    break
                if item["target"] in visited:
                    continue
                visited.add(item["target"])
                hits.append({**item, "via": curr, "hop": hop})
                next_frontier.append(item["target"])
            if len(hits) == limit:
                break
        frontier = next_frontier

    mcp.verify_active_grant(project, owner, grant, agent)
    return {**first, "hits": hits, "count": len(hits), "hop_depth": hop_depth}


def _agent_query(project: NotebookProject, owner: Path, action: str, params: dict, term: str, limit: int) -> dict:
    # Agent queries never open the owner's index. MCP performs live pre/post grant checks.
    grant, agent = params.get("grant_id"), params.get("agent_id")
    hop_depth = params.get("hop_depth", 1)
    if type(hop_depth) is not int or not 1 <= hop_depth <= _MAX_HOP_DEPTH:
        raise ValueError("invalid_neighborhood_hop_depth")
    if action == "inspect":
        from .notebook_graph_mcp import notebook_graph_inspect

        return notebook_graph_inspect(project, grant, agent, term, owner=owner, limit=limit, hop_depth=hop_depth)
    if action == "search":
        if hop_depth != 1:
            raise ValueError("invalid_neighborhood_hop_depth")
        result = mcp.notebook_search(project, grant, agent, term, owner=owner)
    elif action == "outgoing":
        return _agent_outgoing(project, owner, grant, agent, term, limit, hop_depth=hop_depth)
    elif action == "backlinks":
        return _agent_backlinks(project, owner, grant, agent, term, limit, hop_depth=hop_depth)
    else:
        raise ValueError("unsupported_agent_neighborhood")
    hits = result["hits"][:limit]
    return {**result, "hits": hits, "count": len(hits)}


def handle(project: NotebookProject, owner: Path, action: str, params: dict[str, Any]) -> dict:
    """Read one bounded selection. Only the owner Studio can request the unfiltered view."""
    allowed = {
        "inspect": "node_id",
        "search": "query",
        "backlinks": "target",
        "outgoing": "source",
        "stale": None,
        "mentions": "page_id",
    }
    if action not in allowed or set(params) - {allowed[action], "agent_id", "grant_id", "limit", "revision", "hop_depth"}:
        raise ValueError("invalid_neighborhood_request")
    limit = params.get("limit", _MAX_RESULTS)
    hop_depth = params.get("hop_depth", 1)
    term = params.get(allowed[action], "") if allowed[action] else ""
    if type(limit) is not int or not 1 <= limit <= _MAX_RESULTS:
        raise ValueError("invalid_neighborhood_limit")
    if type(hop_depth) is not int or not 1 <= hop_depth <= _MAX_HOP_DEPTH:
        raise ValueError("invalid_neighborhood_hop_depth")
    if allowed[action] and (not isinstance(term, str) or not term.strip() or len(term) > 512 or "\0" in term):
        raise ValueError("invalid_neighborhood_selection")
    snapshot = keeps._check_owner_and_project(project, owner, params)
    if params.get("revision", snapshot.revision) != snapshot.revision:
        raise ValueError("stale_project_revision")
    if "agent_id" in params or "grant_id" in params or action == "inspect":
        result = _agent_query(project, owner, action, params, term, limit)
    else:
        if hop_depth != 1:
            raise ValueError("invalid_neighborhood_hop_depth")
        if action == "mentions":
            hits = [asdict(item) for item in NotebookLinks(snapshot).unlinked_mentions(term, limit)]
        else:
            try:
                cached_hits = _try_cached_query(project, owner, snapshot, action, term, limit)
                if cached_hits is not None:
                    hits = cached_hits
                else:
                    view = _project(project, owner, snapshot)
                    hits = _cached(project, owner, view, action, term, limit)
                    _validate_view(project, owner, view)
            except (sqlite3.DatabaseError, OSError, KeyError, json.JSONDecodeError) as exc:
                # The file index is shared with Local Store. Never repair it by deleting it,
                # and never silently fall back to an unpersisted :memory: database.
                raise NeighborhoodIndexError(
                    "neighborhood_index_unavailable",
                    f"persistent neighborhood index unavailable ({type(exc).__name__})",
                ) from exc
        result = {"project_id": snapshot.project_id, "revision": snapshot.revision, "hits": hits, "count": len(hits)}
    if project.read().revision != snapshot.revision:
        raise ValueError("stale_project_revision")
    return result


def search_hit_ids(
    project: NotebookProject,
    owner: Path,
    *,
    agent_id: str,
    grant_id: str,
    query: str,
    revision: str,
    limit: int = 20,
) -> tuple[str, ...]:
    """Reopen a granted search at its original revision and return ranked IDs only."""
    from .notebook_research_index import selection_index

    # Keep both identity fields present so an invalid binding cannot select the owner path.
    request = {
        "agent_id": agent_id,
        "grant_id": grant_id,
        "query": query,
        "revision": revision,
        "limit": limit,
    }
    index = selection_index(project, owner, "search", request)
    return tuple(hit.id for hit in index.search(query, limit=limit))
