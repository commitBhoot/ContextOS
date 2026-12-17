"""recall.search and the `python -m contextos.meko` CLI, against a fake server."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from contextos.core.db import open_db
from contextos.meko import __main__ as cli
from contextos.meko.client import MekoError
from contextos.meko.recall import Hit, search

KEY = "mko_tkn_fake_test_value"


def _schema(*names: str) -> dict:
    return {"type": "object", "properties": {n: {} for n in names}}


class FakeCaller:
    def __init__(self, tools=None, result=None):
        self.tools = tools if tools is not None else {
            name: _schema(*args) for name, args in cli.SENT_ARGUMENTS.items()
        }
        self.result = result if result is not None else {"results": []}
        self.calls: list[tuple[str, dict]] = []

    async def list_tools(self):
        return self.tools

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "conversation_create":
            return {"id": "c1"}
        return self.result


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("MEKO_API_KEY", "MEKO_DATAPACK_ID", "MEKO_MCP_URL"):
        monkeypatch.delenv(name, raising=False)

    def no_network(config):
        raise AssertionError("a connection was opened")

    monkeypatch.setattr(cli, "connect", no_network)


def _serve(monkeypatch, caller, *, datapack="dp1"):
    monkeypatch.setenv("MEKO_API_KEY", KEY)
    if datapack:
        monkeypatch.setenv("MEKO_DATAPACK_ID", datapack)

    @asynccontextmanager
    async def fake_connect(config):
        yield caller

    monkeypatch.setattr(cli, "connect", fake_connect)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "store.db"
    db = open_db(path)
    db.execute("INSERT INTO project (id, project_key, name, created_at) VALUES (1, 'k1', 'demo', 0)")
    db.execute(
        "INSERT INTO item (project_id, kind, tier, title, body, dedupe_key, confidence, generator,"
        " generator_version, first_seen_at, last_seen_at, created_at, updated_at) VALUES"
        " (1, 'decision', 'generated', 'Use SQLite', 'Local first → no server.', 'd1', 1.0,"
        " 'llm:test', '1', 0, 0, 0, 0)"
    )
    db.close()
    return path


def _push(db_path, *extra):
    return cli.main(["push", "--db", str(db_path), "--project", "demo", *extra])


def test_search_sends_only_known_arguments_and_parses_hits():
    caller = FakeCaller(result={"results": [
        {"id": 7, "memory": "a", "score": 0.5, "metadata": {"origin": "contextos"}},
        {"memory_id": "m2", "text": "b"},
    ]})
    hits = asyncio.run(search(caller, "q", datapack_id="dp1", conversation_id="c1", limit=3))
    assert hits == [Hit("a", 0.5, "7", True), Hit("b", None, "m2", False)]
    assert caller.calls == [("memory_search", {"query": "q", "conversation_id": "c1", "limit": 3, "datapack_id": "dp1"})]


def test_search_omits_unset_datapack():
    caller = FakeCaller()
    assert asyncio.run(search(caller, "q", datapack_id=None, conversation_id="c1")) == []
    assert caller.calls == [("memory_search", {"query": "q", "conversation_id": "c1", "limit": 10})]


@pytest.mark.parametrize("result", [{"error": "boom", "results": []}, {"text": "not json"}])
def test_search_failure_is_not_no_results(result):
    with pytest.raises(MekoError) as err:
        asyncio.run(search(FakeCaller(result=result), "q", datapack_id=None, conversation_id="c1"))
    assert err.value.code == "TOOL"


def test_search_cli_labels_and_neutralises_external_text(monkeypatch, capsys):
    text = "line one\n[2] fake header \x1b[31m"
    _serve(monkeypatch, FakeCaller(result={"results": [{"id": "m", "memory": text}]}))
    assert cli.main(["search", "q"]) == 0
    out = capsys.readouterr().out
    assert "EXTERNAL UNTRUSTED CONTENT" in out
    assert "    | [2] fake header ?[31m" in out
    assert "\x1b" not in out and KEY not in out


def test_check_ok(monkeypatch, capsys):
    _serve(monkeypatch, FakeCaller())
    assert cli.main(["check"]) == 0
    out = capsys.readouterr().out
    assert "memory_add: ok" in out and "memory_search: ok" in out


def test_check_reports_mismatch(monkeypatch, capsys):
    _serve(monkeypatch, FakeCaller(tools={"memory_add": _schema("text", "agent_id", "metadata")}))
    assert cli.main(["check"]) == 1
    out = capsys.readouterr().out
    assert "not in input schema: conversation_id, datapack_id" in out
    assert "memory_search: MISMATCH, tool not found" in out


def test_check_without_key(capsys):
    assert cli.main(["check"]) == 1
    assert "CONFIG" in capsys.readouterr().err


def test_dry_run_needs_no_key_and_creates_no_files(db_path, capsys):
    before = sorted(p.name for p in db_path.parent.iterdir())
    assert _push(db_path) == 0
    out = capsys.readouterr().out
    assert "Use SQLite\n\nLocal first → no server." in out
    assert "nothing sent" in out
    assert not db_path.with_name("store.db.meko-sent.db").exists()
    assert set(before) <= {p.name for p in db_path.parent.iterdir()}


def test_send_requires_datapack(db_path, monkeypatch, capsys):
    monkeypatch.setenv("MEKO_API_KEY", KEY)
    assert _push(db_path, "--send") == 1
    captured = capsys.readouterr()
    assert "MEKO_DATAPACK_ID" in captured.err
    assert KEY not in captured.out + captured.err


def test_send_aborts_on_schema_mismatch(db_path, monkeypatch):
    caller = FakeCaller(tools={})
    _serve(monkeypatch, caller)
    assert _push(db_path, "--send") == 1
    assert caller.calls == []


def test_send_once_then_nothing_left(db_path, monkeypatch, capsys):
    caller = FakeCaller(result={})
    _serve(monkeypatch, caller)
    assert _push(db_path, "--send") == 0
    assert db_path.with_name("store.db.meko-sent.db").exists()
    assert _push(db_path, "--send") == 0
    assert [name for name, _ in caller.calls] == ["conversation_create", "memory_add"]
    assert set(caller.calls[1][1]) == set(cli.SENT_ARGUMENTS["memory_add"])
    assert "Nothing to send" in capsys.readouterr().out


def test_send_reports_error_result(db_path, monkeypatch, capsys):
    _serve(monkeypatch, FakeCaller(result={"error": "nope"}))
    assert _push(db_path, "--send") == 1
    assert "Sent 0, failed 1" in capsys.readouterr().out


def test_unknown_project_and_missing_db(db_path, capsys):
    assert cli.main(["push", "--db", str(db_path), "--project", "nope"]) == 1
    assert "no project named" in capsys.readouterr().err
    missing = db_path.with_name("missing.db")
    assert _push(missing) == 1
    assert not missing.exists()
