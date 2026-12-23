from __future__ import annotations

import json

from core import check, digest, encode, identifier, uid

OPS = {
    "create": "Create a scientific record",
    "revise": "Append a revision using the current revision",
    "list": "List latest records",
    "open": "Read an exact revision",
    "history": "Read revision history",
    "graph": "Inspect evidence and claim links",
    "lineage": "Read what a record links to and which latest records link to it",
}
KINDS = {
    "question",
    "hypothesis",
    "experiment",
    "trial",
    "result",
    "finding",
    "decision",
    "artifact",
}


def records(w):
    w.db.execute("""CREATE TABLE IF NOT EXISTS records(
      id TEXT, revision INTEGER, kind TEXT, title TEXT, body TEXT, author TEXT,
      links TEXT, artifact TEXT, digest TEXT, PRIMARY KEY(id,revision))""")


def fetch(w, key, revision=None):
    sql = "SELECT * FROM records WHERE id=?"
    params = [identifier(key)]
    if revision is not None:
        sql += " AND revision=?"
        params.append(int(revision))
    row = w.db.execute(sql + " ORDER BY revision DESC LIMIT 1", params).fetchone()
    check(row, "record_missing")
    value = dict(row)
    for field in ("links", "artifact"):
        value[field] = json.loads(value[field])
    return value


def execute(w, op, a):
    records(w)
    if op == "list":
        return w.rows("""SELECT id,kind,title,max(revision) AS revision,digest FROM records
                         GROUP BY id ORDER BY max(rowid) DESC LIMIT 100""")
    if op == "history":
        return w.rows(
            "SELECT id,revision,title,digest FROM records WHERE id=? ORDER BY revision DESC LIMIT 100",
            (identifier(a["id"]),),
        )
    if op == "graph":
        return [
            {"id": r["id"], "links": fetch(w, r["id"])["links"]}
            for r in execute(w, "list", {})
        ]
    if op == "lineage":
        key = fetch(w, a["id"])["id"]
        latest = w.rows("SELECT id,kind,title,max(revision) AS revision,links FROM records GROUP BY id")
        named = {r["id"]: {f: r[f] for f in ("id", "kind", "title", "revision")} for r in latest}
        links = {r["id"]: json.loads(r["links"]) for r in latest}
        return {
            "links": [{**link, "title": named[link["id"]]["title"]} for link in links[key]],
            "linked_from": [
                # `revision` is the linking record's own. `to_revision` is the one it cites here.
                {**named[source], "relation": link["relation"], "to_revision": link["revision"]}
                for source, targets in links.items()
                for link in targets
                if link["id"] == key
            ],
        }
    if op == "open":
        record = fetch(w, a["id"], a.get("revision"))
        if ref := record["artifact"]:
            path = w.source(ref["path"])
            check(path.is_file(), "artifact_missing")
            check(
                path.stat().st_size <= 16777216
                and digest(path.read_bytes()) == ref["digest"],
                "artifact_changed",
            )
        return record
    prev = {}
    if op == "revise":
        prev = fetch(w, a["id"])
        check(a["revision"] == prev["revision"], "revision_conflict")
    key = prev.get("id", identifier(a.get("id", uid())))
    revision = prev.get("revision", 0) + 1
    kind = prev.get("kind", a.get("kind"))
    check(kind in KINDS, "invalid_kind")
    title = a.get("title", prev.get("title"))
    check(isinstance(title, str) and 0 < len(title.strip()) <= 200, "invalid_title")
    links = a.get("links", prev.get("links", []))
    check(isinstance(links, list) and len(links) <= 50, "invalid_links")
    for link in links:
        check(
            link["relation"]
            in ("supports", "contradicts", "derived_from", "tests", "reports"),
            "invalid_relation",
        )
        target = fetch(w, link["id"], link["revision"])
        check(link["revision"] == target["revision"], "invalid_reference")
    artifact = prev.get("artifact")
    if "path" in a:
        path = w.source(a["path"])
        check(path.is_file() and path.stat().st_size <= 16777216, "invalid_artifact")
        artifact = {"path": a["path"], "digest": digest(path.read_bytes())}
    body = a.get("body", prev.get("body", ""))
    check(isinstance(body, str) and len(body) <= 65536, "invalid_body")
    values = (
        key,
        revision,
        kind,
        title,
        body,
        identifier(a.get("author", "local")),
        encode(links),
        encode(artifact),
    )
    checksum = digest(encode(values).encode())
    check(
        not w.db.execute(
            "SELECT 1 FROM records WHERE id=? AND revision=?", (key, revision)
        ).fetchone(),
        "duplicate_record",
    )
    w.db.execute("INSERT INTO records VALUES(?,?,?,?,?,?,?,?,?)", (*values, checksum))
    w.emit("forge", "record.saved", key, {"revision": revision, "digest": checksum})
    return fetch(w, key, revision)
