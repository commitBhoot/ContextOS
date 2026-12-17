import json
import os
import sqlite3
from pathlib import Path

import pytest

from contextos.core import open_db
from contextos.ingest import ContextModeAdapter, ingest_source
from ingest_helpers import add_event, create_context_mode_db

OPTS = {"project_key": "proj-test", "project_name": "Test project"}


def count(db: sqlite3.Connection, sql: str, *p) -> int:
    return int(db.execute(sql, p).fetchone()[0])


def run(store, cm_path, **extra):
    a = ContextModeAdapter(cm_path)
    try:
        return ingest_source(store, a, **{**OPTS, **extra})
    finally:
        a.close()


@pytest.fixture
def env(tmp_path: Path):
    cm_path = tmp_path / "context.db"
    up = create_context_mode_db(cm_path)
    store = open_db(tmp_path / "store.db")
    state = {"up": up, "store": store}
    yield tmp_path, cm_path, state
    for k in ("up", "store"):
        try:
            state[k].close()
        except Exception:
            pass


def test_ingest_twice_yields_zero_duplicates_cursor_and_run_bookkeeping(env):
    _, cm_path, s = env
    up, store = s["up"], s["store"]
    for i in range(7):
        add_event(up, kind="cmd" if i % 2 else "prompt", tool="Bash" if i % 2 else None,
                  key=f"Bash:ls {i}" if i % 2 else None)
    add_event(up, kind="brand_new_kind")
    r1 = run(store, cm_path, batch_size=3)
    assert r1.status == "ok"
    assert r1.inserted == 8
    r2 = run(store, cm_path, batch_size=3)
    assert r2.inserted == 0
    assert count(store, "SELECT count(*) c FROM source_record") == 8
    assert count(store, "SELECT count(*) c FROM (SELECT source_ref FROM source_record GROUP BY source_ref HAVING count(*) > 1)") == 0
    cp = store.execute("SELECT cursor_kind, cursor_value, upstream_row_count, upstream_schema_version FROM checkpoint").fetchone()
    assert dict(cp) == {"cursor_kind": "seq", "cursor_value": 8, "upstream_row_count": 8, "upstream_schema_version": 11}
    assert count(store, "SELECT count(*) c FROM source_record WHERE kind = 'other'") == 1
    assert count(store, "SELECT count(*) c FROM ingest_run WHERE status = 'ok'") == 2
    assert count(store, "SELECT record_count c FROM session") == 8
    # new upstream rows are picked up incrementally
    add_event(up, kind="edit", tool="Edit", path="src/a.ts")
    r3 = run(store, cm_path)
    assert r3.inserted == 1
    assert count(store, "SELECT count(*) c FROM source_record WHERE path = 'src/a.ts' AND source_ref = 'events:9'") == 1
    # raw tier immutability enforced by DB
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        store.execute("UPDATE source_record SET body_redacted = 'x'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.execute("DELETE FROM source_record")


def test_simulated_crash_mid_batch_then_resume_no_loss_no_duplicates(env):
    _, cm_path, s = env
    up, store = s["up"], s["store"]
    for _ in range(10):
        add_event(up)
    calls = 0

    def crash_in_batch_1(p):
        nonlocal calls
        if p.stage == "after_insert" and p.batch == 1 and p.index == 1:
            calls += 1
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError, match="simulated crash"):
        run(store, cm_path, batch_size=3, fault_hook=crash_in_batch_1)
    assert calls == 1
    # batch 0 committed with its checkpoint; batch 1 rolled back entirely
    assert count(store, "SELECT count(*) c FROM source_record") == 3
    assert count(store, "SELECT cursor_value c FROM checkpoint") == 3
    assert count(store, "SELECT count(*) c FROM ingest_run WHERE status = 'failed'") == 1

    # crash between inserts and checkpoint write
    def crash_before_cp(p):
        if p.stage == "before_checkpoint" and p.batch == 0:
            raise RuntimeError("crash before checkpoint")

    with pytest.raises(RuntimeError, match="crash before checkpoint"):
        run(store, cm_path, batch_size=3, fault_hook=crash_before_cp)
    assert count(store, "SELECT count(*) c FROM source_record") == 3
    r = run(store, cm_path, batch_size=3)
    assert r.status == "ok"
    assert r.inserted == 7
    assert count(store, "SELECT count(*) c FROM source_record") == 10
    assert count(store, "SELECT count(DISTINCT source_seq) c FROM source_record") == 10
    assert count(store, "SELECT min(source_seq) c FROM source_record") == 1
    assert count(store, "SELECT max(source_seq) c FROM source_record") == 10
    assert count(store, "SELECT record_count c FROM session") == 10


def test_purge_detection_deleted_upstream_rows_are_tombstoned_our_copies_kept(env):
    _, cm_path, s = env
    up, store = s["up"], s["store"]
    for _ in range(5):
        add_event(up)
    run(store, cm_path)
    up.execute("DELETE FROM events WHERE seq IN (1, 2)")
    add_event(up)
    r = run(store, cm_path)
    assert "purge" in r.anomalies, r.anomalies
    assert r.tombstoned == 2
    assert r.inserted == 1
    tombs = [f"{t[0]}:{t[1]}" for t in store.execute("SELECT source_ref, reason FROM source_tombstone ORDER BY source_ref")]
    assert tombs == ["events:1:purged", "events:2:purged"]
    assert count(store, "SELECT count(*) c FROM source_record") == 6
    assert count(store, "SELECT count(*) c FROM source_anomaly WHERE kind = 'purge'") == 1
    # steady state: no repeated anomaly
    r2 = run(store, cm_path)
    assert len(r2.anomalies) == 0


def test_db_recreation_seq_regression_detected_changed_content_becomes_version_2(env):
    _, cm_path, s = env
    up, store = s["up"], s["store"]
    add_event(up, body="first body")
    add_event(up, body="second body")
    add_event(up, body="third body")
    run(store, cm_path)
    up.close()
    os.remove(cm_path)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.exists(str(cm_path) + suffix):
            os.remove(str(cm_path) + suffix)
    up2 = s["up"] = create_context_mode_db(cm_path)
    add_event(up2, body="first body")           # events:1 same content -> dup
    add_event(up2, body="second body CHANGED")  # events:2 new content -> version 2
    r = run(store, cm_path)
    assert "file_recreated" in r.anomalies or "cursor_regression" in r.anomalies, r.anomalies
    assert "hash_changed" in r.anomalies
    assert r.inserted == 1
    assert r.dup == 1
    assert r.changed == 1
    v = store.execute("SELECT version, body_redacted FROM source_record WHERE source_ref = 'events:2' ORDER BY version").fetchall()
    assert [(x[0], x[1]) for x in v] == [(1, "second body"), (2, "second body CHANGED")]
    assert [f"{t[0]}:{t[1]}" for t in store.execute("SELECT source_ref, reason FROM source_tombstone")] == ["events:3:reset"]
    assert count(store, "SELECT cursor_value c FROM checkpoint") == 2


def test_unknown_upstream_schema_version_is_refused_nothing_ingested(tmp_path: Path):
    for v in (12, 99, 0):
        cm_path = tmp_path / f"context-{v}.db"
        up = create_context_mode_db(cm_path, v)
        store = open_db(tmp_path / f"store-{v}.db")
        try:
            add_event(up)
            r = run(store, cm_path)
            assert r.status == "refused", f"v{v}"
            assert count(store, "SELECT count(*) c FROM source_record") == 0
            assert count(store, "SELECT count(*) c FROM ingest_run WHERE status = 'refused'") == 1
            assert count(store, "SELECT count(*) c FROM source_anomaly WHERE kind = 'schema_version_unknown'") == 1
            run(store, cm_path)  # second refusal does not duplicate the open anomaly
            assert count(store, "SELECT count(*) c FROM source_anomaly WHERE kind = 'schema_version_unknown'") == 1
            assert count(store, "SELECT count(*) c FROM checkpoint") == 0
        finally:
            up.close()
            store.close()


def test_read_only_adapter_never_writes_to_the_context_mode_db(env):
    _, cm_path, s = env
    add_event(s["up"])
    before = cm_path.read_bytes()
    run(s["store"], cm_path)
    assert cm_path.read_bytes() == before


def test_secrets_never_appear_in_stored_bodies_meta_fts_or_db_file_bytes(env):
    tmp_path, cm_path, s = env
    up, store = s["up"], s["store"]
    secrets = ["sk-ant-api03-SECRETSECRETSECRETSECRET1234", "AKIAIOSFODNN7EXAMPLE", "TopSecretPassw0rd!", "ghp_" + "Z" * 36]
    add_event(up, kind="cmd", tool="Bash", key=f"Bash:export ANTHROPIC_API_KEY={secrets[0]}",
              body=f"ok\npassword={secrets[2]}\naws {secrets[1]}\ntoken {secrets[3]}")
    run(store, cm_path)
    rec = dict(store.execute("SELECT body_redacted, upstream_meta, redaction_count, redactions, redaction_ruleset, byte_len "
                             "FROM source_record").fetchone())
    dump = json.dumps(rec)
    for secret in secrets:
        assert secret not in dump, f"leaked {secret}"
    assert rec["redaction_count"] == 3
    for red in json.loads(rec["redactions"]):
        assert rec["body_redacted"][red["start"]:red["end"]].startswith("[REDACTED:")
    assert rec["redaction_ruleset"].startswith("redact-v1-")
    # FTS cannot find the secret
    assert count(store, "SELECT count(*) c FROM record_fts WHERE record_fts MATCH ?", '"TopSecretPassw0rd"') == 0
    store.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.close()
    data = (tmp_path / "store.db").read_bytes()
    wal = tmp_path / "store.db-wal"
    if wal.exists():
        data += wal.read_bytes()
    for secret in secrets:
        assert secret.encode() not in data, f"secret bytes on disk: {secret}"
