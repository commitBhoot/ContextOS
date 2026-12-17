"""Shared SQLite access. Raw source DBs are only ever opened read-only."""
from __future__ import annotations
import sqlite3
from importlib import resources
from pathlib import Path

SCHEMA_VERSION = 1


class SchemaStaleError(RuntimeError):
    code = "SCHEMA_STALE"


def _pragmas(db: sqlite3.Connection) -> None:
    # foreign_keys and busy_timeout are per-connection: re-issue on every open.
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 5000")


def open_db(path: str | Path = ":memory:") -> sqlite3.Connection:
    """Open (creating if empty) a ContextOS DB. Applies schema.sql when user_version == 0."""
    db = sqlite3.connect(str(path), isolation_level=None)  # explicit transaction control
    db.row_factory = sqlite3.Row
    _pragmas(db)
    v = db.execute("PRAGMA user_version").fetchone()[0]
    if v > SCHEMA_VERSION:
        db.close()
        raise SchemaStaleError(f"DB schema {v} newer than code {SCHEMA_VERSION}")
    if v == 0:
        db.executescript(resources.files("contextos.core").joinpath("schema.sql").read_text("utf-8"))
    return db


def open_readonly(path: str | Path) -> sqlite3.Connection:
    """Open a foreign DB (e.g. Context Mode) strictly read-only."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 5000")
    return db
