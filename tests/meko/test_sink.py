import asyncio
import json
import hashlib

import pytest

from contextos.core import open_db
from contextos.meko.client import MekoError
from contextos.meko.sink import Ledger, PushResult, pending, push

SECRET = "ghp_" + "a1B2c3D4e5" * 4  # fake, built at runtime


class FakeCaller:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)  # per call: dict result or exception; then {}
        self.calls = []

    async def list_tools(self):
        return {}

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        outcome = self.outcomes.pop(0) if self.outcomes else {}
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def db():
    conn = open_db()
    yield conn
    conn.close()


@pytest.fixture
def ledger(tmp_path):
    led = Ledger(tmp_path / "ledger.db")
    yield led
    led.close()


def add_project(db, key, name):
    return db.execute(
        "INSERT INTO project (project_key, name, created_at) VALUES (?, ?, 0)", (key, name)
    ).lastrowid


def add_item(db, project_id, title, body="", status="open", seen=1):
    db.execute(
        "INSERT INTO item (project_id, kind, tier, status, title, body, dedupe_key, confidence, "
        "generator, generator_version, first_seen_at, last_seen_at, created_at, updated_at) "
        "VALUES (?, 'decision', 'generated', ?, ?, ?, ?, 1.0, 'llm:test', '1', 0, ?, 0, 0)",
        (project_id, status, title, body, "dk-" + title, seen),
    )


def run(caller, memories, ledger, datapack_id="dp"):
    return asyncio.run(push(caller, memories, ledger, datapack_id=datapack_id, conversation_id="c1"))


def three(db):
    pid = add_project(db, "k1", "one")
    for n, title in enumerate(("c", "b", "a")):
        add_item(db, pid, title, seen=n + 1)


def test_memory_shape_and_arguments(db, ledger):
    add_item(db, add_project(db, "k1", "one"), "Use SQLite", "Because.")
    [memory] = pending(db, ledger, "one", 10)
    key = hashlib.sha256(b"k1dk-Use SQLite").hexdigest()
    assert memory.key == key
    assert memory.text == "Use SQLite\n\nBecause."
    assert memory.metadata == {
        "origin": "contextos", "item_key": key, "kind": "decision", "tier": "generated"
    }
    caller = FakeCaller()
    assert run(caller, [memory], ledger) == PushResult(1, 0, None)
    assert caller.calls == [("memory_add", {
        "text": memory.text, "agent_id": "contextos",
        "metadata": json.dumps(memory.metadata), "datapack_id": "dp",
        "conversation_id": "c1",
    })]


def test_no_datapack_argument_when_unset(db, ledger):
    three(db)
    caller = FakeCaller()
    run(caller, pending(db, ledger, "k1", 1), ledger, datapack_id=None)
    assert "datapack_id" not in caller.calls[0][1]
    assert len(pending(db, ledger, "k1", 10)) == 2


def test_secret_is_redacted_before_send(db, ledger):
    pid = add_project(db, "k1", "one")
    add_item(db, pid, f"token {SECRET}", f"the token is {SECRET} ok")
    caller = FakeCaller()
    run(caller, pending(db, ledger, "one", 10), ledger)
    assert len(caller.calls) == 1
    assert SECRET not in repr(caller.calls)


def test_ledger_prevents_resend(db, tmp_path):
    three(db)
    first = Ledger(tmp_path / "l.db")
    memories = pending(db, first, "one", 2)
    assert [m.text for m in memories] == ["a", "b"]
    run(FakeCaller(), memories, first)
    first.close()

    reopened = Ledger(tmp_path / "l.db")
    assert [m.text for m in pending(db, reopened, "one", 2)] == ["c"]
    caller = FakeCaller()
    assert run(caller, memories, reopened) == PushResult(0, 0, None)
    assert caller.calls == []
    assert not reopened.has("other", memories[0].key)
    reopened.close()


def test_ledger_not_written_on_failure(db, ledger):
    three(db)
    memories = pending(db, ledger, "one", 10)
    caller = FakeCaller(MekoError("TOOL", "boom"), {"error": "nope"})
    assert run(caller, memories, ledger) == PushResult(1, 2, None)
    assert [ledger.has("dp", m.key) for m in memories] == [False, False, True]


@pytest.mark.parametrize("code", ["QUOTA", "AUTH", "TRANSPORT"])
def test_stops_on_fatal_error(db, ledger, code):
    three(db)
    memories = pending(db, ledger, "one", 10)
    caller = FakeCaller({}, MekoError(code, "boom"))
    assert run(caller, memories, ledger) == PushResult(1, 1, code)
    assert len(caller.calls) == 2
    assert [ledger.has("dp", m.key) for m in memories] == [True, False, False]


def test_excludes_other_projects_and_closed_items(db, ledger):
    mine = add_project(db, "k1", "one")
    other = add_project(db, "k2", "two")
    add_item(db, mine, "mine")
    add_item(db, mine, "done", status="resolved")
    add_item(db, mine, "old", status="superseded")
    add_item(db, other, "theirs")
    for ref in ("one", "k1"):
        assert [m.text for m in pending(db, ledger, ref, 10)] == ["mine"]
    assert pending(db, ledger, "missing", 10) == []


def test_ambiguous_name_is_refused(db, ledger):
    add_item(db, add_project(db, "k1", "same"), "x")
    add_project(db, "k2", "same")
    with pytest.raises(MekoError) as info:
        pending(db, ledger, "same", 10)
    assert info.value.code == "CONFIG"
    assert [m.text for m in pending(db, ledger, "k1", 10)] == ["x"]
