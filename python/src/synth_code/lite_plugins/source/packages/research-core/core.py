from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

from schema import FIELDS, require_arguments


class RefusalError(ValueError):
    """A refusal that says more than its code. `facts` go beside the code and never hold source text."""

    def __init__(self, code, **facts):
        super().__init__(code)
        self.facts = facts


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def encode(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def uid():
    return uuid.uuid4().hex


def identifier(value):
    check(
        isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", value),
        "invalid_id",
    )
    return value


# These run outside the workspace transaction because they wait on another process.
UNHELD = {("rhodes", "orchestra_inspect"), ("rhodes", "orchestra_replay"), ("index", "ask")}


class Workspace:
    def __init__(self, path, installed):
        self.root = Path(path).resolve(strict=True)
        self.installed = installed
        self.home = self.root / ".synth" / "research"
        for folder in [self.home.parent, self.home]:
            check(not folder.is_symlink(), "unsafe_workspace")
            folder.mkdir(mode=0o700, exist_ok=True)
        os.umask(0o077)
        db = self.home / "local.sqlite"
        check(not db.is_symlink(), "unsafe_database")
        self.db = sqlite3.connect(db, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS grants(plugin TEXT PRIMARY KEY, generation TEXT);
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, plugin TEXT, kind TEXT,
          object TEXT, payload TEXT, created REAL);
        CREATE TABLE IF NOT EXISTS identity(root TEXT PRIMARY KEY);
        """)
        self.db.execute(
            "INSERT INTO identity SELECT ? WHERE NOT EXISTS(SELECT 1 FROM identity)",
            (str(self.root),),
        )
        check(
            self.db.execute("SELECT root FROM identity").fetchone()[0]
            == str(self.root),
            "workspace_moved",
        )

    def source(self, relative):
        check(
            isinstance(relative, str) and relative and not Path(relative).is_absolute(),
            "denied",
        )
        path = self.root / relative
        check(
            path.resolve() == path
            and ".." not in path.parts
            and path.is_relative_to(self.root),
            "denied",
        )
        check(
            path != self.root
            and path.parts[len(self.root.parts)] not in {".git", ".synth"}
            and not any(p.startswith(".") for p in Path(relative).parts),
            "denied",
        )
        return path

    def generation(self, name):
        row = self.db.execute(
            "SELECT generation FROM grants WHERE plugin=?", (name,)
        ).fetchone()
        return row[0] if row and name in self.installed else None

    def emit(self, plugin, kind, obj, payload):
        self.db.execute(
            "INSERT INTO events(plugin,kind,object,payload,created) VALUES(?,?,?,?,?)",
            (plugin, kind, obj, encode(payload), time.time()),
        )

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def call(self, plugin, op, args, owner=False):
        check(
            isinstance(args, dict) and len(encode(args).encode()) <= 262144,
            "invalid_arguments",
        )
        if (plugin, op) in UNHELD:
            return self.dispatch(plugin, op, args, owner)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            result = self.dispatch(plugin, op, args, owner)
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def dispatch(self, plugin, op, args, owner):
        if plugin == "research":
            check(op in FIELDS["research"], "unknown_operation")
            require_arguments(plugin, op, args)
            if op in ("enable", "disable"):
                name = args["plugin"]
                check(owner and name in self.installed, "denied")
                if op == "enable":
                    self.db.execute(
                        "INSERT OR IGNORE INTO grants VALUES(?,?)", (name, uid())
                    )
                else:
                    self.db.execute("DELETE FROM grants WHERE plugin=?", (name,))
            return {n: bool(self.generation(n)) for n in self.installed}
        check(self.generation(plugin), "plugin_disabled")
        if op == "events":
            require_arguments(plugin, op, args)
            events = self.rows(
                "SELECT * FROM events WHERE plugin=? AND seq>? ORDER BY seq LIMIT 100",
                (plugin, int(args.get("after", 0))),
            )
            for event in events:
                event["payload"] = json.loads(event["payload"])
            return events
        if (
            not owner
            and plugin == "rhodes"
            and op == "submit"
            and args.get("model") != "fixture"
        ):
            check(
                os.environ.get("SYNTH_RESEARCH_MCP_PROVIDER") == args.get("provider")
                and args.get("provider") in ("synth", "codex")
                and os.environ.get("SYNTH_RESEARCH_MCP_MODEL") == args.get("model"),
                "inference_not_enabled",
            )
        mod = importlib.import_module(plugin + "_lite")
        check(op in mod.OPS, "unknown_operation")
        require_arguments(plugin, op, args)
        return mod.execute(self, op, args)
