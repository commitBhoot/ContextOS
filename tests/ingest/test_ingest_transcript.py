import json
import os
import re
import sqlite3
from pathlib import Path

import pytest

from contextos.core import open_db
from contextos.ingest import TranscriptAdapter, ingest_source
from ingest_helpers import assistant_line, transcript_line, user_line

OPTS = {"project_key": "proj-t", "project_name": "Transcript project"}


def count(db: sqlite3.Connection, sql: str) -> int:
    return int(db.execute(sql).fetchone()[0])


@pytest.fixture
def env(tmp_path: Path):
    proj_dir = tmp_path / "projects" / "C--work-proj"
    proj_dir.mkdir(parents=True)
    store = open_db(tmp_path / "store.db")

    def run(**extra):
        return ingest_source(store, TranscriptAdapter(proj_dir), **{**OPTS, **extra})

    yield proj_dir, store, run
    store.close()


def base_transcript() -> str:
    return "".join([
        transcript_line({"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-12-15T08:00:00Z",
                         "sessionId": "tsess-1"}),
        user_line("u1", None, "Please add an ingest runner"),
        assistant_line("a1", "u1", [{"type": "thinking", "thinking": "", "signature": "sig"}]),
        assistant_line("a2", "a1", [{"type": "text", "text": "Sure, reading files."}]),
        assistant_line("a3", "a2", [{"type": "tool_use", "id": "toolu_1", "name": "Read",
                                     "input": {"file_path": "src/ingest.ts"}}]),
        user_line("u2", "a3", [{"tool_use_id": "toolu_1", "type": "tool_result",
                                "content": [{"type": "text", "text": "file contents"}]}]),
        transcript_line({"type": "file-history-snapshot", "messageId": "x", "snapshot": {}}),
        transcript_line({"type": "system", "subtype": "hook", "uuid": "s1", "timestamp": "2026-12-15T08:00:09Z"}),
        '{"type":"user", this is not json\n',
    ])


def _null(v):
    return "null" if v is None else v


def test_transcript_mapping_unknown_types_skipped_idempotent_reingest(env):
    proj_dir, store, run = env
    (proj_dir / "tsess-1.jsonl").write_bytes(base_transcript().encode())
    r1 = run()
    assert r1.status == "ok"
    assert r1.inserted == 4
    assert "parse_error" in r1.anomalies
    rows = ["|".join(str(_null(x)) for x in r) for r in store.execute(
        "SELECT source_ref, kind, role, tool, path, parent_ref FROM source_record ORDER BY source_seq")]
    assert rows == [
        "tsess-1.jsonl#u1|prompt|user|null|null|null",
        "tsess-1.jsonl#a2|assistant|assistant|null|null|tsess-1.jsonl#a1",
        "tsess-1.jsonl#a3|tool_call|assistant|Read|src/ingest.ts|tsess-1.jsonl#a2",
        "tsess-1.jsonl#u2|tool_result|tool|null|null|tsess-1.jsonl#a3",
    ]
    sess = dict(store.execute("SELECT external_session_id, agent, cwd, git_branch, record_count FROM session").fetchone())
    assert sess == {"external_session_id": "tsess-1", "agent": "claude-code", "cwd": "C:/work/proj",
                    "git_branch": "main", "record_count": 4}
    r2 = run()
    assert r2.inserted == 0
    assert count(store, "SELECT count(*) c FROM source_record") == 4
    assert count(store, "SELECT count(*) c FROM checkpoint WHERE cursor_kind = 'byte_offset' AND stream_key = 'tsess-1.jsonl'") == 1


def test_partial_trailing_line_is_not_consumed_until_complete_appends_are_incremental(env):
    proj_dir, store, run = env
    f = proj_dir / "tsess-1.jsonl"
    l1 = user_line("u1", None, "hello")
    l2 = assistant_line("a1", "u1", [{"type": "text", "text": "world"},
                                     {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls"}}])
    f.write_bytes((l1 + l2[:20]).encode())
    assert run().inserted == 1
    assert count(store, "SELECT cursor_value c FROM checkpoint") == len(l1.encode())
    with open(f, "ab") as fh:
        fh.write(l2[20:].encode())
    r = run()
    assert r.inserted == 2
    refs = [x[0] for x in store.execute("SELECT source_ref FROM source_record ORDER BY id")]
    assert refs == ["tsess-1.jsonl#u1", "tsess-1.jsonl#a1", "tsess-1.jsonl#a1:1"]


def test_transcript_crash_mid_batch_then_resume_no_loss_no_duplicates(env):
    proj_dir, store, run = env
    content = ""
    parent = None
    for i in range(12):
        content += user_line(f"u{i}", parent, f"msg {i}")
        parent = f"u{i}"
    (proj_dir / "tsess-1.jsonl").write_bytes(content.encode())

    def boom(p):
        if p.stage == "after_insert" and p.batch == 1 and p.index == 3:
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run(batch_size=5, fault_hook=boom)
    assert count(store, "SELECT count(*) c FROM source_record") == 5
    r = run(batch_size=5)
    assert r.inserted == 7
    assert count(store, "SELECT count(DISTINCT source_ref) c FROM source_record") == 12
    assert count(store, "SELECT count(*) c FROM source_record") == 12


def test_rewritten_transcript_changed_line_becomes_version_2_deleted_file_tombstoned(env):
    proj_dir, store, run = env
    f = proj_dir / "tsess-1.jsonl"
    sub = proj_dir / "tsess-1" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-1.jsonl").write_bytes(user_line("s1", None, "subagent task", "tsess-1").encode())
    f.write_bytes((user_line("u1", None, "original prompt")
                   + assistant_line("a1", "u1", [{"type": "text", "text": "answer"}])).encode())
    assert run().inserted == 3
    # file rewritten: first line differs, second line identical
    os.remove(f)
    a1 = re.sub(r'"timestamp":"[^"]+"', '"timestamp":"2026-12-15T09:00:00.000Z"',
                assistant_line("a1", "u1", [{"type": "text", "text": "answer"}]), count=1)
    f.write_bytes((user_line("u1", None, "edited prompt") + a1).encode())
    r = run()
    assert "file_recreated" in r.anomalies, r.anomalies
    assert r.changed == 1
    assert r.dup == 1
    v = store.execute("SELECT version, body_redacted FROM source_record WHERE source_ref = 'tsess-1.jsonl#u1' ORDER BY version").fetchall()
    assert [(x[0], x[1]) for x in v] == [(1, "original prompt"), (2, "edited prompt")]
    # subagent file deleted upstream -> tombstone, raw copy kept
    os.remove(sub / "agent-1.jsonl")
    r3 = run()
    assert "purge" in r3.anomalies
    assert [f"{t[0]}:{t[1]}" for t in store.execute("SELECT source_ref, reason FROM source_tombstone")] == \
        ["tsess-1/subagents/agent-1.jsonl#s1:file_deleted"]
    assert count(store, "SELECT count(*) c FROM source_record WHERE stream_key = 'tsess-1/subagents/agent-1.jsonl'") == 1
    assert len(run().anomalies) == 0  # tombstoned once


def test_secrets_in_transcript_tool_input_are_redacted(env):
    proj_dir, store, run = env
    secret = "sk-ant-api03-" + "Q" * 40
    (proj_dir / "tsess-1.jsonl").write_bytes(assistant_line("a1", None, [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": f'curl -H "x-api-key: {secret}" api'}}]).encode())
    run()
    dump = json.dumps([dict(r) for r in store.execute("SELECT * FROM source_record")])
    assert secret not in dump
    assert re.search(r"\[REDACTED:(api_key|password)\]", dump)
