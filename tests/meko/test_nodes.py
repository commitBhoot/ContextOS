import asyncio
from contextlib import asynccontextmanager

import pytest

from contextos.meko import tool
from contextos.meko.client import MekoConfig, MekoError
from contextos.meko.nodes import NodeCache, TTL_SECONDS, words

MEMORIES = [("m1", "Raw records are never changed."), ("m2", "Search defaults to the extracted tier."),
            ("m3", "A changed upstream hash is stored as a version 2 row.")]


def test_only_matching_items_are_returned():
    source, matches = NodeCache(MEMORIES).lookup("are raw records ever changed", 5)
    assert source == "cache" and matches[0][0].id == "m1"
    assert "m2" not in [item.id for item, _ in matches]


def test_unrelated_question_is_a_miss_and_the_copy_expires():
    now = [0.0]
    cache = NodeCache(MEMORIES, clock=lambda: now[0])
    assert cache.lookup("which licence applies", 5) is None
    assert cache.fresh()
    now[0] = TTL_SECONDS
    assert not cache.fresh()


def test_hits_open_no_connection_and_personal_fields_are_dropped():
    opened, calls = [], []

    class Caller:
        async def call(self, name, arguments):
            calls.append(name)
            if name == "conversation_create":
                return {"id": "c1"}
            if name == "memory_get_all":
                return {"memories": [{"id": i, "data": t, "user_email": "a@example.com"} for i, t in MEMORIES],
                        "total_pages": 1}
            return {"results": []}

    @asynccontextmanager
    async def connector(config):
        opened.append(1)
        yield Caller()

    config = MekoConfig(api_key="k", datapack_id="dp", url="https://example.invalid")

    def ask(query):
        return asyncio.run(tool.search_shared(query, 3, config=config, connector=connector))

    first, second = ask("are raw records changed"), ask("search tier defaults")
    assert len(opened) == 1 and calls == ["conversation_create", "memory_get_all"]
    assert second["results"][0]["id"] == "m2" and "example.com" not in str(first)
    assert ask("which licence applies")["served_from"] == "meko search"
    assert calls[-1] == "memory_search"


def test_one_shared_word_is_a_miss():
    assert NodeCache([("m", "Redaction applies before anything is stored.")]).lookup("which licence applies", 5) is None


def test_a_one_word_difference_gets_its_own_answer():
    cache = NodeCache([("codex", "Codex transcript ingest skips tool output."),
                       ("claude", "Claude transcript ingest keeps tool output.")])
    for name in ("codex", "claude"):
        assert cache.lookup(f"how does transcript ingest handle tool output for {name}", 1)[1][0][0].id == name


@pytest.mark.parametrize("a, b", [("class", "classes"), ("process", "processes"), ("policy", "policies"),
                                  ("entry", "entries"), ("status", "statuses"), ("run", "running"),
                                  ("log", "logged"), ("change", "changed")])
def test_word_forms_match(a, b):
    assert words(a) == words(b)


def test_deleted_conversation_is_reopened_while_loading():
    created = []

    class Caller:
        async def call(self, name, arguments):
            if name == "conversation_create":
                created.append(1)
                return {"id": f"c{len(created)}"}
            if arguments["conversation_id"] == "dead":
                raise MekoError("TOOL", "conversation not found")
            return {"memories": [{"id": "m1", "data": "Raw records are never changed."}], "total_pages": 1}

    @asynccontextmanager
    async def connector(config):
        yield Caller()

    config = MekoConfig(api_key="k", datapack_id="dp", url="https://example.invalid")
    tool._conversations[(config.url, "dp")] = "dead"
    result = asyncio.run(tool.search_shared("raw records changed", 3, config=config, connector=connector))
    assert result["results"][0]["id"] == "m1" and created == [1]
