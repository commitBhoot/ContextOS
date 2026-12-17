"""`python -m contextos.ingest`: the command-line path from a transcript file to a usable store."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from contextos.core import open_db
from contextos.ingest.__main__ import main
from contextos.retrieval import create_service

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "examples" / "sample_session.jsonl"


def _run(db: Path, transcript: Path, project: str = "atlas") -> int:
    return main(["--db", str(db), "--project", project, "--transcript", str(transcript)])


def _count(db: Path, sql: str) -> int:
    conn = open_db(db)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _line(uuid: str, text: str) -> str:
    return json.dumps({"type": "user", "uuid": uuid, "sessionId": "s1", "timestamp": "2026-01-15T10:00:00.000Z",
                       "message": {"role": "user", "content": text}}) + "\n"


def test_sample_loads_into_a_fresh_store_and_compiles(tmp_path, capsys):
    db = tmp_path / "store.db"
    assert _run(db, SAMPLE) == 0
    out = capsys.readouterr().out
    assert "14 new, 0 already stored" in out
    assert "redactions:  0" in out
    assert _count(db, "SELECT count(*) FROM item") > 0
    assert _count(db, "SELECT count(*) FROM summary") == 1

    conn = open_db(db)
    try:
        package = create_service(conn).compile_agent_context(
            {"project": "atlas", "task": "How are upstream edits handled?", "token_budget": 1500})
    finally:
        conn.close()
    assert "append-only" in package["md"]


def test_second_run_adds_nothing(tmp_path, capsys):
    db = tmp_path / "store.db"
    assert _run(db, SAMPLE) == 0
    items = _count(db, "SELECT count(*) FROM item")
    capsys.readouterr()

    assert _run(db, SAMPLE) == 0
    captured = capsys.readouterr()
    assert "records:     0 new" in captured.out
    assert captured.err == ""
    assert _count(db, "SELECT count(*) FROM source_record") == 14
    assert _count(db, "SELECT count(*) FROM item") == items


def test_only_the_named_file_is_read(tmp_path):
    (tmp_path / "wanted.jsonl").write_text(_line("a", "Please keep the importer small and readable."), encoding="utf-8")
    (tmp_path / "other.jsonl").write_text(_line("b", "This neighbouring session must not be loaded."), encoding="utf-8")
    db = tmp_path / "store.db"
    assert _run(db, tmp_path / "wanted.jsonl") == 0
    assert _count(db, "SELECT count(*) FROM source_record") == 1


def test_secrets_are_redacted_and_not_printed(tmp_path, capsys):
    secret = "not-a-real-" + "value-for-this-test"  # assembled so no secret-shaped literal sits in the repo
    path = tmp_path / "t.jsonl"
    path.write_text(_line("a", f"The setting is password={secret} for the local importer."), encoding="utf-8")
    db = tmp_path / "store.db"
    assert _run(db, path) == 0
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    assert "redactions:  0" not in captured.out
    assert _count(db, f"SELECT count(*) FROM source_record WHERE instr(body_redacted, '{secret}') > 0") == 0


def test_missing_transcript_fails_without_creating_a_store(tmp_path):
    db = tmp_path / "store.db"
    with pytest.raises(SystemExit) as exc:
        _run(db, tmp_path / "absent.jsonl")
    assert exc.value.code == 2
    assert not db.exists()


def test_unusable_store_path_reports_an_error(tmp_path, capsys):
    assert _run(tmp_path / "no-such-dir" / "store.db", SAMPLE) == 1
    assert "contextos-ingest:" in capsys.readouterr().err


def test_quickstart_commands_work_end_to_end(tmp_path):
    pytest.importorskip("mcp")
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    db = str(tmp_path / "store.db")
    commands = [
        ["-m", "contextos.ingest", "--db", db, "--project", "atlas", "--transcript", str(SAMPLE)],
        [str(ROOT / "tools" / "demo.py"), "--db", db, "--project", "atlas"],
    ]
    for args in commands:
        done = subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr
    assert "append-only" in done.stdout
