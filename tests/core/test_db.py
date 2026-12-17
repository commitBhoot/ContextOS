import sqlite3, pytest
from contextos.core import open_db, SCHEMA_VERSION


def test_schema_applies_and_version_set():
    db = open_db(":memory:")
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("select count(*) from sqlite_master where type='table'").fetchone()[0] > 15


def test_source_record_is_immutable():
    db = open_db(":memory:")
    # guard triggers exist (row-level behaviour is covered by the ingest tests)
    names = {r[0] for r in db.execute("select name from sqlite_master where type='trigger'")}
    assert {"source_record_immutable", "source_record_no_delete"} <= names
