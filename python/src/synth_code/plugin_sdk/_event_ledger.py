"""Local event and effect custody (SUB-1958, SUB-1959).

Only the host opens this database. Mutations are trusted local SQL. Calls to
external systems occur after claim, and a receipt is required to settle one.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .event_catalog import (
    EventAction,
    EventCatalog,
    EventConsumer,
    EventContract,
    EventDenied,
    EventLifetime,
    EventScope,
    check_timestamp,
    digest,
    encode,
    label,
    positive,
    stored_event_field,
)

_QUEUE = 256
_DDL = """
CREATE TABLE IF NOT EXISTS origins(seq INTEGER PRIMARY KEY,pin TEXT,local INTEGER,actor TEXT);
CREATE TABLE IF NOT EXISTS attempts(operation TEXT PRIMARY KEY,count INTEGER);
CREATE TABLE IF NOT EXISTS grants(scope TEXT PRIMARY KEY,generation INTEGER,permissions TEXT,
 roles TEXT,active INTEGER,paused INTEGER,expiry INTEGER,budget INTEGER,selection TEXT);
CREATE TABLE IF NOT EXISTS routes(scope TEXT,generation INTEGER,channel TEXT,target TEXT,
 action TEXT,rule TEXT,cost INTEGER,pin TEXT,PRIMARY KEY(scope,generation,channel,target,action));
CREATE TABLE IF NOT EXISTS journal(seq INTEGER PRIMARY KEY AUTOINCREMENT,scope TEXT,
 generation INTEGER,channel TEXT,event TEXT,producer TEXT,revision INTEGER,cause TEXT,
 stamp TEXT,data TEXT,source_cursor TEXT,cursor TEXT UNIQUE,signature TEXT,
 UNIQUE(scope,generation,channel,event));
CREATE INDEX IF NOT EXISTS journal_scope ON journal(scope,generation,channel,seq);
CREATE TABLE IF NOT EXISTS positions(scope TEXT,generation INTEGER,channel TEXT,
 revision INTEGER,cursor TEXT,gap INTEGER,PRIMARY KEY(scope,generation,channel));
CREATE TABLE IF NOT EXISTS effects(operation TEXT PRIMARY KEY,seq INTEGER,scope TEXT,generation INTEGER,
 target TEXT,action TEXT,rule TEXT,cost INTEGER,pin TEXT,selection TEXT,
 status TEXT,reason TEXT,receipt TEXT,started INTEGER);
CREATE INDEX IF NOT EXISTS effects_scope ON effects(scope,generation,status);
CREATE INDEX IF NOT EXISTS effects_seq ON effects(seq);
CREATE TABLE IF NOT EXISTS gaps(scope TEXT,generation INTEGER,channel TEXT,low_water INTEGER,PRIMARY KEY(scope,generation,channel));
CREATE TRIGGER IF NOT EXISTS evict_effects AFTER DELETE ON journal BEGIN
 INSERT INTO gaps VALUES(old.scope,old.generation,old.channel,old.seq)
   ON CONFLICT(scope,generation,channel) DO UPDATE SET low_water=max(low_water,excluded.low_water);
 DELETE FROM attempts WHERE operation IN (SELECT operation FROM effects WHERE seq=old.seq);
 DELETE FROM effects WHERE seq=old.seq;
 DELETE FROM origins WHERE seq=old.seq;
END;
CREATE TABLE IF NOT EXISTS views(scope TEXT,generation INTEGER,target TEXT,revision INTEGER,
 snapshot TEXT,PRIMARY KEY(scope,generation,target));
"""


@dataclass(frozen=True, slots=True)
class EventReceipt:
    operation: str
    event_id: str
    target: str
    action: EventAction
    status: str
    reason: str
    receipt: str | None


@dataclass(frozen=True, slots=True)
class EventClaim:
    operation: str
    target: str
    action: EventAction
    rule: str
    revision: int
    cost_micros: int
    context: str
    attempt: int


def channel(contract: EventContract, arguments: dict) -> str:
    return digest([contract.wire_name, arguments])


def _mutation_boundary(action, _name, _field, _database, _source):
    if action in (
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_SAVEPOINT,
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_DETACH,
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class EventLedger:
    """Use one connection per worker on a private host-owned path."""

    def __init__(self, path: Path, catalog: EventCatalog, *, clock=time.time):
        self.catalog = catalog
        self._clock = clock
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise EventDenied("private_storage_required")
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=3)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA busy_timeout=3000")
            self.db.executescript(_DDL)
        except Exception:
            self.db.close()
            raise
        self.volatile = {}

    @classmethod
    def read_only(cls, path: Path, catalog: EventCatalog, *, clock=time.time) -> EventLedger:
        """Open an existing private journal without schema initialization or a writer."""
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_mode & 0o077 or before.st_nlink != 1):
            raise EventDenied("private_storage_required")
        reader = cls.__new__(cls)
        reader.catalog = catalog
        reader._clock = clock
        reader.volatile = {}
        reader.db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.25)
        try:
            reader.db.row_factory = sqlite3.Row
            after = path.lstat()
            if before.st_mode != after.st_mode or not os.path.samestat(before, after):
                raise EventDenied("ledger_changed")
            return reader
        except BaseException:
            reader.db.close()
            raise

    def close(self):
        self.db.close()
        self.volatile.clear()

    @contextmanager
    def _write(self):
        if self.db.in_transaction:
            # A page is one transaction. A rejected item must abort the enclosing write.
            yield self.db
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def authorize(
        self,
        scope: EventScope,
        *,
        grants: frozenset[str],
        roles: frozenset[str] = frozenset(),
        expires_at: int | None = None,
        budget_micros: int = 0,
        selection: str = "initial",
    ):
        label(selection)
        if type(budget_micros) is not int or not 0 <= budget_micros < 2**53:
            raise EventDenied("invalid_budget")
        if expires_at is not None:
            positive(expires_at)
        if len(roles) > 128 or not grants <= {
            "emit",
            "subscribe",
            "read",
            "publish_host",
            "publish_external",
            *EventAction,
        }:
            raise EventDenied("invalid_grants")
        for role in roles:
            label(role)
        with self._write() as db:
            old = db.execute("SELECT generation FROM grants WHERE scope=?", (scope.key,)).fetchone()
            if old and old[0] >= scope.generation:
                raise EventDenied("generation_must_advance")
            db.execute(
                "INSERT OR REPLACE INTO grants VALUES(?,?,?,?,1,0,?,?,?)",
                (
                    scope.key,
                    scope.generation,
                    encode(sorted(grants)),
                    encode(sorted(roles)),
                    expires_at,
                    budget_micros,
                    selection,
                ),
            )
            db.execute("DELETE FROM routes WHERE scope=?", (scope.key,))
            db.execute("DELETE FROM views WHERE scope=?", (scope.key,))
            db.execute(
                "UPDATE effects SET status='cancelled',reason='generation_changed' WHERE scope=? AND status='queued'",
                (scope.key,),
            )

    def _authority(self, scope, *required):
        row = self.db.execute(
            "SELECT * FROM grants WHERE scope=? AND generation=?", (scope.key, scope.generation)
        ).fetchone()
        if row is None or not row["active"]:
            raise EventDenied("revoked_or_stale")
        if row["expiry"] is not None and self._clock() >= row["expiry"]:
            raise EventDenied("provider_expired")
        if not set(required) <= set(stored_event_field(row["permissions"], list)):
            raise EventDenied("missing_permission")
        return row

    def revoke(self, scope):
        with self._write() as db:
            args = (scope.key, scope.generation)
            db.execute("UPDATE grants SET active=0 WHERE scope=? AND generation=?", args)
            db.execute(
                "UPDATE effects SET status='cancelled',reason='revoked' WHERE scope=? AND generation=? AND status='queued'",
                args,
            )
            db.execute("DELETE FROM views WHERE scope=? AND generation=?", args)

    def pause(self, scope, paused: bool):
        if type(paused) is not bool:
            raise EventDenied("invalid_pause")
        with self._write() as db:
            self._authority(scope)
            db.execute("UPDATE grants SET paused=? WHERE scope=?", (paused, scope.key))

    def select(self, scope, selection: str):
        label(selection)
        with self._write() as db:
            self._authority(scope)
            db.execute("UPDATE grants SET selection=? WHERE scope=?", (selection, scope.key))

    def discover(self, scope, audience: str) -> list[dict]:
        if audience not in {"local", "host", "external"}:
            raise EventDenied("audience_denied")
        permissions = ["subscribe"]
        if audience != "local":
            permissions.append(f"publish_{audience}")
        self._authority(scope, *permissions)
        return [c.descriptor() for c in self.catalog.contracts() if audience in c.audiences]

    def subscribe(
        self, scope: EventScope, name: str, version: int, arguments: dict, consumer: EventConsumer
    ):
        contract = self.catalog.resolve(name, version)
        contract.check(scope, arguments)
        if "local" not in contract.audiences:
            raise EventDenied("audience_denied")
        if (
            contract.projection_only or contract.lifetime != EventLifetime.OCCURRENCE
        ) and consumer.action != EventAction.PROJECT:
            raise EventDenied("passive_only")
        with self._write() as db:
            authority = self._authority(scope, "subscribe")
            self._allow(authority, consumer.action, consumer.target)
            if consumer.cost_micros:
                self._authority(scope, "spend")
            args = (
                scope.key,
                scope.generation,
                channel(contract, arguments),
                consumer.target,
                consumer.action,
            )
            prior = db.execute(
                "SELECT rule,cost,pin FROM routes WHERE scope=? AND generation=? AND channel=? AND target=? AND action=?",
                args,
            ).fetchone()
            settings = (consumer.rule, consumer.cost_micros, contract.fingerprint)
            if prior:
                if tuple(prior) != settings:
                    raise EventDenied("binding_review_required")
                return
            if (
                db.execute("SELECT count(*) FROM routes WHERE scope=?", (scope.key,)).fetchone()[0]
                >= 128
            ):
                raise EventDenied("subscription_limit")
            db.execute("INSERT INTO routes VALUES(?,?,?,?,?,?,?,?)", (*args, *settings))

    @staticmethod
    def _allow(authority, action, target):
        if action != EventAction.PROJECT and action not in stored_event_field(authority["permissions"], list):
            raise EventDenied("missing_action_permission")
        if action == EventAction.WAKE and target not in stored_event_field(authority["roles"], list):
            raise EventDenied("unauthorized_role")

    def commit(
        self,
        scope: EventScope,
        name: str,
        version: int,
        arguments: dict,
        *,
        event_id: str,
        revision: int,
        cause: str,
        data: dict,
        mutate=None,
        actor_role: str | None = None,
    ) -> tuple[EventReceipt, ...]:
        return self._record(
            scope,
            name,
            version,
            arguments,
            event_id,
            revision,
            cause,
            data,
            scope.installation,
            None,
            False,
            mutate,
            actor_role,
            True,
            None,
        )

    def admit(
        self,
        scope: EventScope,
        name: str,
        version: int,
        arguments: dict,
        *,
        event_id: str,
        revision: int,
        cause: str,
        data: dict,
        source_cursor: str | None,
        producer: str,
        replay: bool = False,
        actor_role: str | None = None,
        timestamp: str | None = None,
    ) -> tuple[EventReceipt, ...]:
        """Host adapter only. The host authenticates producer and role before admission."""
        return self._record(
            scope,
            name,
            version,
            arguments,
            event_id,
            revision,
            cause,
            data,
            producer,
            source_cursor,
            replay,
            None,
            actor_role,
            False,
            timestamp,
        )

    def _record(
        self,
        scope,
        name,
        version,
        arguments,
        event_id,
        revision,
        cause,
        data,
        producer,
        cursor,
        replay,
        mutate,
        actor_role,
        local,
        timestamp,
    ):
        for item in (event_id, cause, producer):
            label(item)
        positive(revision)
        if producer != scope.installation:
            raise EventDenied("producer_mismatch")
        if actor_role is not None:
            label(actor_role)
        if type(replay) is not bool or type(data) is not dict:
            raise EventDenied("invalid_occurrence")
        if cursor is not None and (type(cursor) is not str or not 0 < len(cursor.encode()) <= 512):
            raise EventDenied("invalid_cursor")
        contract = self.catalog.resolve(name, version)
        contract.check(scope, arguments, data)
        if "local" not in contract.audiences:
            raise EventDenied("audience_denied")
        if timestamp is not None:
            check_timestamp(timestamp)
        key = (scope.key, scope.generation, channel(contract, arguments))
        signature = digest([producer, contract.fingerprint, revision, cause, data, actor_role])
        with self._write() as db:
            auth = self._authority(scope, "emit" if local else "subscribe")
            if contract.lifetime != EventLifetime.OCCURRENCE:
                if not local:
                    self.check_subscription(scope, contract, arguments)
                if mutate is not None:
                    raise EventDenied("transient_mutation")
                previous = self.volatile.get(key)
                if not previous and len(self.volatile) >= 128:
                    raise EventDenied("volatile_limit")
                if not previous or previous[0] < revision:
                    self.volatile[key] = (
                        revision,
                        {"eventId": event_id, "data": json.loads(encode(data))},
                        local,
                    )
                return ()
            existing = db.execute(
                "SELECT seq,signature FROM journal WHERE scope=? AND generation=? AND channel=? AND event=?",
                (*key, event_id),
            ).fetchone()
            if existing:
                if signature != existing["signature"]:
                    raise EventDenied("event_conflict")
                return self._receipts(existing["seq"])
            position = db.execute(
                "SELECT * FROM positions WHERE scope=? AND generation=? AND channel=?", key
            ).fetchone()
            if position and (position["gap"] or revision <= position["revision"]):
                raise EventDenied("resync_required" if position["gap"] else "out_of_order")
            routes = db.execute(
                "SELECT * FROM routes WHERE scope=? AND generation=? AND channel=? ORDER BY target",
                key,
            ).fetchall()
            if any(route["pin"] != contract.fingerprint for route in routes):
                raise EventDenied("contract_changed")
            if not local and not routes:
                raise EventDenied("not_enrolled")
            if mutate is not None:
                # A nested commit or rollback would split the mutation from its occurrence.
                db.set_authorizer(_mutation_boundary)
                try:
                    mutate(db)
                finally:
                    db.set_authorizer(None)
            stamp = timestamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._clock()))
            opaque = uuid4().hex
            seq = db.execute(
                "INSERT INTO journal(scope,generation,channel,event,producer,revision,cause,stamp,data,source_cursor,cursor,signature) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    *key,
                    event_id,
                    producer,
                    revision,
                    cause,
                    stamp,
                    encode(data),
                    cursor,
                    opaque,
                    signature,
                ),
            ).lastrowid
            db.execute(
                "INSERT INTO origins VALUES(?,?,?,?)",
                (seq, contract.fingerprint, local, actor_role),
            )
            for route in routes:
                self._enqueue(scope, auth, route, seq, event_id, producer, actor_role, replay)
            db.execute(
                "INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,0)",
                (*key, revision, opaque if local else cursor),
            )
            db.execute(
                """DELETE FROM journal WHERE seq IN
                (SELECT seq FROM journal WHERE scope=? AND generation=? AND channel=? ORDER BY seq DESC LIMIT -1 OFFSET 1024)
                AND NOT EXISTS(SELECT 1 FROM effects WHERE effects.seq=journal.seq AND status IN ('queued','in_doubt'))""",
                key,
            )
            return self._receipts(seq)

    def _enqueue(self, scope, auth, route, seq, event_id, producer, actor_role, replay):
        action, target = route["action"], route["target"]
        self._allow(auth, action, target)
        operation = digest([scope.key, scope.generation, producer, event_id, target, action])
        if self.db.execute("SELECT 1 FROM effects WHERE operation=?", (operation,)).fetchone():
            return
        status, reason = "queued", "accepted"
        if replay and action != EventAction.PROJECT:
            status, reason = "declined", "replay"
        elif actor_role is not None and action == EventAction.WAKE:
            status, reason = "declined", "agent_output"
        elif action == EventAction.PROJECT:
            self.db.execute(
                """UPDATE effects SET status='superseded',reason='newer_snapshot'
               WHERE scope=? AND generation=? AND target=? AND action='project' AND status='queued'
               AND seq IN (SELECT seq FROM journal WHERE channel=?)""",
                (scope.key, scope.generation, target, route["channel"]),
            )
        count = self.db.execute(
            "SELECT count(*) FROM effects WHERE scope=? AND generation=? AND status IN ('queued','in_doubt')",
            (scope.key, scope.generation),
        ).fetchone()[0]
        if count >= _QUEUE:
            raise EventDenied("backpressure")
        self.db.execute(
            "INSERT INTO effects VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
            (
                operation,
                seq,
                scope.key,
                scope.generation,
                target,
                action,
                route["rule"],
                route["cost"],
                route["pin"],
                auth["selection"],
                status,
                reason,
                None,
            ),
        )

    def _receipts(self, seq: int) -> tuple[EventReceipt, ...]:
        rows = self.db.execute(
            "SELECT effects.*,event FROM effects JOIN journal USING(seq) WHERE seq=? ORDER BY target,action",
            (seq,),
        )
        return tuple(
            EventReceipt(
                r["operation"],
                r["event"],
                r["target"],
                EventAction(r["action"]),
                r["status"],
                r["reason"],
                r["receipt"],
            )
            for r in rows
        )

    def _effect(self, scope, operation):
        row = self.db.execute(
            """SELECT effects.*,journal.* FROM effects JOIN journal USING(seq)
            WHERE operation=? AND effects.scope=? AND effects.generation=?""",
            (operation, scope.key, scope.generation),
        ).fetchone()
        if row is None:
            raise EventDenied("unknown_operation")
        return row

    def receipt(self, scope, operation: str) -> EventReceipt:
        self._authority(scope, "subscribe")
        effect = self._effect(scope, operation)
        return next(item for item in self._receipts(effect["seq"]) if item.operation == operation)

    def pending(self, scope) -> tuple[EventReceipt, ...]:
        self._authority(scope, "subscribe")
        rows = self.db.execute(
            "SELECT DISTINCT seq FROM effects WHERE scope=? AND generation=? AND status IN ('queued','in_doubt') ORDER BY seq LIMIT ?",
            (scope.key, scope.generation, _QUEUE),
        )
        return tuple(
            r for row in rows for r in self._receipts(row[0]) if r.status in {"queued", "in_doubt"}
        )

    def claim(self, scope, operation: str, *, rule: str = "v1") -> EventClaim:
        with self._write() as db:
            auth = self._authority(scope, "subscribe")
            row = self._effect(scope, operation)
            self._allow(auth, row["action"], row["target"])
            if row["status"] != "queued":
                raise EventDenied("not_dispatchable")
            if auth["paused"] or auth["selection"] != row["selection"]:
                raise EventDenied("paused_or_changed_selection")
            if rule != row["rule"] or row["pin"] not in {
                c.fingerprint for c in self.catalog.contracts()
            }:
                raise EventDenied("pinned_behavior_unavailable")
            if row["cost"] > auth["budget"]:
                raise EventDenied("budget_exhausted")
            now = int(self._clock())
            # A replaced grant cannot settle its old claims. Retain those receipts and
            # count all starts toward the rate limit, but reserve slots for this grant.
            count = db.execute(
                "SELECT count(*) FROM effects WHERE scope=? AND generation=? AND status='in_doubt'",
                (scope.key, scope.generation),
            ).fetchone()[0]
            if count >= 8:
                raise EventDenied("concurrency_limit")
            if (
                db.execute(
                    "SELECT count(*) FROM effects WHERE scope=? AND started>?",
                    (scope.key, now - 60),
                ).fetchone()[0]
                >= 60
            ):
                raise EventDenied("rate_limit")
            db.execute("UPDATE grants SET budget=budget-? WHERE scope=?", (row["cost"], scope.key))
            db.execute(
                "UPDATE effects SET status='in_doubt',reason='awaiting_receipt',started=? WHERE operation=?",
                (now, operation),
            )
            attempt = db.execute(
                "INSERT INTO attempts VALUES(?,1) ON CONFLICT(operation) DO UPDATE SET count=count+1 RETURNING count",
                (operation,),
            ).fetchone()[0]
            return EventClaim(
                operation,
                row["target"],
                EventAction(row["action"]),
                rule,
                row["revision"],
                row["cost"],
                row["data"],
                attempt,
            )

    def finish(
        self,
        scope,
        operation: str,
        *,
        receipt: str,
        attempt: int = 1,
        not_applied: bool = False,
        snapshot: dict | None = None,
    ) -> EventReceipt:
        """Resolve by provider evidence. Only confirmed non-application can retry."""
        label(receipt)
        if type(not_applied) is not bool:
            raise EventDenied("invalid_disposition")
        with self._write() as db:
            auth = self._authority(scope, "subscribe")
            row = self._effect(scope, operation)
            current = db.execute(
                "SELECT count FROM attempts WHERE operation=?", (operation,)
            ).fetchone()
            if type(attempt) is not int or current is None or attempt != current[0]:
                raise EventDenied("stale_attempt")
            if row["status"] == "done" and row["receipt"] == receipt and not not_applied:
                return self.receipt(scope, operation)
            if row["status"] != "in_doubt":
                raise EventDenied("not_in_flight")
            if auth["paused"] or auth["selection"] != row["selection"]:
                raise EventDenied("paused_or_changed_selection")
            if not_applied:
                if row["receipt"] == receipt:
                    raise EventDenied("stale_receipt")
                db.execute(
                    "UPDATE grants SET budget=budget+? WHERE scope=?", (row["cost"], scope.key)
                )
            if snapshot is not None:
                self._authority(scope, "read")
                if (
                    not_applied
                    or row["action"] != "project"
                    or type(snapshot) is not dict
                    or len(encode(snapshot)) > 8192
                ):
                    raise EventDenied("invalid_snapshot")
                changed = db.execute(
                    """INSERT INTO views VALUES(?,?,?,?,?)
                  ON CONFLICT(scope,generation,target) DO UPDATE SET revision=excluded.revision,snapshot=excluded.snapshot
                  WHERE excluded.revision>views.revision""",
                    (scope.key, scope.generation, row["target"], row["revision"], encode(snapshot)),
                )
                if not changed.rowcount:
                    raise EventDenied("stale_snapshot")
            status, reason = (
                ("queued", "confirmed_not_applied") if not_applied else ("done", "confirmed")
            )
            db.execute(
                "UPDATE effects SET status=?,reason=?,receipt=? WHERE operation=?",
                (status, reason, receipt, operation),
            )
            return self.receipt(scope, operation)

    def snapshot(self, scope, target: str) -> dict | None:
        self._authority(scope, "read", "subscribe")
        row = self.db.execute(
            "SELECT snapshot FROM views WHERE scope=? AND generation=? AND target=?",
            (scope.key, scope.generation, target),
        ).fetchone()
        return stored_event_field(row[0], dict) if row else None

    def cancel(self, scope, operation: str) -> None:
        with self._write() as db:
            self._authority(scope, "subscribe")
            if self._effect(scope, operation)["status"] != "queued":
                raise EventDenied("not_cancellable")
            db.execute(
                "UPDATE effects SET status='cancelled',reason='cancelled' WHERE operation=?",
                (operation,),
            )

    def cancel_queued(
        self,
        scope: EventScope,
        *,
        target: str | None = None,
        action: EventAction | None = None,
    ) -> int:
        """Cancel queued effects for this scope, optionally narrowed by target and/or action."""
        if target is not None:
            label(target)
        if action is not None and not isinstance(action, EventAction):
            raise EventDenied("invalid_action")
        with self._write() as db:
            self._authority(scope, "subscribe")
            clauses = ["scope=?", "generation=?", "status='queued'"]
            params: list[object] = [scope.key, scope.generation]
            if target is not None:
                clauses.append("target=?")
                params.append(target)
            if action is not None:
                clauses.append("action=?")
                params.append(action.value)
            cursor = db.execute(
                f"UPDATE effects SET status='cancelled',reason='cancelled' WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            return int(cursor.rowcount)

    def next_turn_candidates(
        self,
        scope: EventScope,
        *,
        target: str | None = None,
        rule: str | None = None,
        pin: str | None = None,
    ) -> tuple[tuple[dict, ...], int]:
        """List live, non-gapped, selection-current queued NEXT_TURN effects and excluded count."""
        if target is not None:
            label(target)
        if rule is not None:
            label(rule)
        auth = self._authority(scope, "subscribe")
        self._allow(auth, EventAction.NEXT_TURN, target or "next_turn")
        if auth["paused"]:
            raise EventDenied("paused_or_changed_selection")
        clauses = ["e.scope=?", "e.generation=?", "e.action=?", "e.status='queued'"]
        params: list[object] = [scope.key, scope.generation, EventAction.NEXT_TURN.value]
        if target is not None:
            clauses.append("e.target=?")
            params.append(target)
        rows = self.db.execute(
            f"""SELECT e.operation,e.target,e.rule,e.pin,e.selection,
                       j.event,j.revision,j.data,
                       coalesce(p.gap,0) AS gap
                FROM effects e
                JOIN journal j USING(seq)
                LEFT JOIN positions p
                  ON p.scope=j.scope AND p.generation=j.generation AND p.channel=j.channel
                WHERE {' AND '.join(clauses)}
                ORDER BY e.seq ASC, e.operation ASC""",
            tuple(params),
        ).fetchall()
        contracts = {contract.fingerprint: contract for contract in self.catalog.contracts()}
        candidates: list[dict] = []
        excluded = 0
        for row in rows:
            contract = contracts.get(row["pin"])
            if (
                row["selection"] != auth["selection"]
                or row["gap"]
                or contract is None
                or (rule is not None and row["rule"] != rule)
                or (pin is not None and row["pin"] != pin)
            ):
                excluded += 1
                continue
            candidates.append(
                {
                    "operation": row["operation"],
                    "event": row["event"],
                    "target": row["target"],
                    "rule": row["rule"],
                    "revision": row["revision"],
                    "data": row["data"],
                    "pin": row["pin"],
                    "name": contract.name,
                    "version": contract.version,
                }
            )
        return tuple(candidates), excluded

    def cursor(self, scope, contract: EventContract, arguments: dict) -> str | None:
        self._authority(scope, "subscribe")
        contract.check(scope, arguments)
        row = self.db.execute(
            "SELECT cursor,gap FROM positions WHERE scope=? AND generation=? AND channel=?",
            (scope.key, scope.generation, channel(contract, arguments)),
        ).fetchone()
        if row and row["gap"]:
            raise EventDenied("resync_required")
        return row[0] if row else None

    def check_subscription(self, scope, contract, arguments):
        self._authority(scope, "subscribe")
        contract.check(scope, arguments)
        if not self.db.execute(
            "SELECT 1 FROM routes WHERE scope=? AND generation=? AND channel=? AND pin=?",
            (scope.key, scope.generation, channel(contract, arguments), contract.fingerprint),
        ).fetchone():
            raise EventDenied("not_enrolled")

    def mark_gap(self, scope, contract: EventContract, arguments: dict) -> None:
        with self._write() as db:
            self._authority(scope, "subscribe")
            contract.check(scope, arguments)
            db.execute(
                """INSERT INTO positions VALUES(?,?,?,0,NULL,1)
                ON CONFLICT(scope,generation,channel) DO UPDATE SET gap=1""",
                (scope.key, scope.generation, channel(contract, arguments)),
            )

    def receive_page(
        self,
        scope: EventScope,
        contract: EventContract,
        arguments: dict,
        *,
        expected: str | None,
        cursor: str | None,
        items: list[dict],
        replay: bool = False,
    ) -> tuple[EventReceipt, ...]:
        """Advance the opaque resume position only after every intended disposition is durable."""
        if (
            len(items) > 64
            or cursor is not None
            and (type(cursor) is not str or not 0 < len(cursor.encode()) <= 512)
        ):
            raise EventDenied("invalid_page")
        with self._write() as db:
            if self.cursor(scope, contract, arguments) != expected:
                raise EventDenied("stale_page")
            key = (scope.key, scope.generation, channel(contract, arguments))
            self.check_subscription(scope, contract, arguments)
            receipts = []
            for item in items:
                receipts.extend(
                    self.admit(
                        scope,
                        contract.name,
                        contract.version,
                        arguments,
                        source_cursor=cursor,
                        producer=scope.installation,
                        replay=replay,
                        **item,
                    )
                )
            if contract.lifetime == EventLifetime.OCCURRENCE:
                db.execute(
                    """INSERT INTO positions VALUES(?,?,?,0,?,0)
                   ON CONFLICT(scope,generation,channel) DO UPDATE SET cursor=excluded.cursor""",
                    (*key, cursor),
                )
            return tuple(receipts)

    def resync(
        self,
        scope: EventScope,
        contract: EventContract,
        arguments: dict,
        *,
        cursor: str,
        revision: int,
    ):
        """Resume at a host-verified snapshot after a reported gap. Never replay actions."""
        positive(revision)
        contract.check(scope, arguments)
        if type(cursor) is not str or not 0 < len(cursor.encode()) <= 512:
            raise EventDenied("invalid_cursor")
        with self._write() as db:
            self._authority(scope, "subscribe", "read")
            changed = db.execute(
                """UPDATE positions SET cursor=?,revision=?,gap=0
                WHERE scope=? AND generation=? AND channel=? AND gap=1 AND revision<=?""",
                (
                    cursor,
                    revision,
                    scope.key,
                    scope.generation,
                    channel(contract, arguments),
                    revision,
                ),
            )
            if not changed.rowcount:
                raise EventDenied("invalid_recovery")

    def read(self, scope, operation: str) -> dict:
        self._authority(scope, "read", "subscribe")
        row = self._effect(scope, operation)
        contract = next((c for c in self.catalog.contracts() if c.fingerprint == row["pin"]), None)
        if contract is None:
            raise EventDenied("pinned_behavior_unavailable")
        return {
            key: row[key]
            for key in ("event", "producer", "revision", "cause", "stamp", "source_cursor")
        } | {"name": contract.name, "version": contract.version, "data": stored_event_field(row["data"], dict)}
