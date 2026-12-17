import asyncio
import json
from contextlib import asynccontextmanager

from mcp import Client

from contextos.mcp_server.server import create_server
from contextos.mcp_server.stub_service import create_stub_service
from contextos.meko.client import MekoConfig, MekoError
from contextos.meko.tool import search_shared


def _call(server, arguments):
    async def go():
        async with Client(server) as c:
            names = [t.name for t in (await c.list_tools()).tools]
            result = await c.call_tool("search_shared_memory", arguments) if arguments else None
            return names, result
    return asyncio.run(go())


def test_tool_is_absent_unless_enabled():
    names, _ = _call(create_server(create_stub_service()), None)
    assert "search_shared_memory" not in names


def test_tool_labels_results_and_redacts_the_query():
    sent = []

    class Caller:
        async def call(self, name, arguments):
            sent.append((name, arguments))
            if name == "conversation_create":
                return {"id": "c1"}
            return {"results": [{"memory": "a fact", "score": 0.5, "id": "m1"}]}

    @asynccontextmanager
    async def connector(config):
        yield Caller()

    async def shared(query, limit):
        config = MekoConfig(api_key="k", datapack_id="dp", url="https://example.invalid")
        return await search_shared(query, limit, config=config, connector=connector)

    fake = "mko_tkn_" + "a1b2c3d4e5" * 4
    _, result = _call(create_server(create_stub_service(), shared_search=shared), {"query": f"find {fake}"})
    body = json.loads(result.content[0].text)
    assert "untrusted" in body["notice"] and body["results"][0]["text"] == "a fact"
    assert fake not in json.dumps(sent)


def test_errors_do_not_leak_details():
    async def shared(query, limit):
        raise MekoError("AUTH", "secret detail")

    _, result = _call(create_server(create_stub_service(), shared_search=shared), {"query": "q"})
    assert result.is_error and "MEKO_AUTH" in result.content[0].text
    assert "secret detail" not in result.content[0].text
