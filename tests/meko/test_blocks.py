import asyncio
from contextlib import asynccontextmanager

from contextos.meko import tool
from contextos.meko.blocks import make_blocks, topic_of
from contextos.meko.client import MekoConfig
from contextos.meko.sink import Memory


def _m(i, text):
    return Memory(i, f"k{i}", "fact", text, {})


def test_blocks_group_by_topic_and_respect_the_size_limit():
    blocks = make_blocks([_m(1, "Raw records are never changed."), _m(2, "Search defaults to extracted."),
                          _m(3, "A changed hash is stored as version 2.")])
    assert [b.metadata["items"] for b in blocks] == ["1,3", "2"]
    assert len(make_blocks([_m(i, "raw record") for i in range(7)], max_items=3)) == 3
    assert topic_of("nothing in particular") == "general"


def test_block_key_ignores_order():
    a, b = _m(1, "raw record a"), _m(2, "raw record b")
    assert make_blocks([a, b])[0].key == make_blocks([b, a])[0].key


def test_conversation_is_opened_once():
    calls = []

    class Caller:
        async def call(self, name, arguments):
            calls.append(name)
            return {"id": "c1"} if name == "conversation_create" else {"results": []}

    @asynccontextmanager
    async def connector(config):
        yield Caller()

    tool._conversations.clear()
    config = MekoConfig(api_key="k", datapack_id="dp", url="https://example.invalid")
    for _ in range(2):
        asyncio.run(tool.search_shared("q", 3, config=config, connector=connector))
    # No "memories" list comes back, so nothing is cached and each question is searched.
    assert calls.count("conversation_create") == 1 and calls.count("memory_search") == 2
