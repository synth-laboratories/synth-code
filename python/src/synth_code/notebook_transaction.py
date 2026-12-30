"""Use a snapshot for notebook reads and reserve the writer only for mutations."""

from __future__ import annotations

import sqlite3

__all__ = ("begin", "begin_snapshot")


def begin_snapshot(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN DEFERRED")


def begin(db: sqlite3.Connection, schema: str, *, reading: bool, wal: bool = True) -> None:
    # Older stores may lack a table. Only bootstrap or upgrade needs DDL on a read.
    if reading:
        existing = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        required = {part.split()[0].split("(")[0] for part in schema.split("CREATE TABLE IF NOT EXISTS ")[1:]}
        if required and required <= existing:
            begin_snapshot(db)
            return
    if wal and db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("BEGIN IMMEDIATE")
    statement = ""
    for line in schema.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    if statement.strip():
        raise sqlite3.ProgrammingError("incomplete notebook schema")
    if reading:
        # Publish first-open schema before entering the same snapshot mode as regular readers.
        db.commit()
        begin_snapshot(db)
