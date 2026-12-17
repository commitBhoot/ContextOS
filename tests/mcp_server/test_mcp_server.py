import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from contextos.mcp_server.server import MAX_RESPONSE_BYTES, cap_response, create_server
from contextos.mcp_server.stub_service import create_stub_service

NAMES = ["search_project_context", "retrieve_session", "get_project_summary", "get_architecture_decisions",
         "get_implementation_history", "get_related_sessions", "get_recent_changes", "compile_agent_context"]
SRC = str(Path(__file__).resolve().parents[2] / "src")


def body(r):
    return json.loads(r.content[0].text)


def run_with(coro_fn, allow=None):
    async def go():
        async with Client(create_server(create_stub_service(), allow)) as c:
            return await coro_fn(c)
    return asyncio.run(go())


def test_lists_exactly_8_tools():
    async def f(c):
        return (await c.list_tools()).tools
    tools = run_with(f)
    assert sorted(t.name for t in tools) == sorted(NAMES)
    for t in tools:
        assert t.annotations.read_only_hint is True
        assert t.annotations.idempotent_hint is True
        assert t.input_schema["type"] == "object"


def test_valid_call_returns_json_text():
    async def f(c):
        return await c.call_tool("search_project_context", {"query": "sqlite", "limit": 2})
    r = run_with(f)
    assert not r.is_error and body(r)["v"] == "1"


BAD = [
    ("search_project_context", {}),
    ("search_project_context", {"query": "x", "limit": 51}),
    ("search_project_context", {"query": "x", "limit": True}),
    ("search_project_context", {"query": "x", "token_budget": 50}),
    ("search_project_context", {"query": "x", "categories": ["nope"]}),
    ("search_project_context", {"query": "x", "extra": 1}),
    ("search_project_context", {"query": "x", "min_score": 1.5}),
    ("get_implementation_history", {"limit": 2}),
    ("get_related_sessions", {"session_id": "a", "query": "b"}),
    ("get_related_sessions", {}),
    ("get_recent_changes", {}),
    ("compile_agent_context", {"task": "x", "token_budget": 100}),
    ("compile_agent_context", {"task": ""}),
]


def test_bad_args_rejected():
    async def f(c):
        out = []
        for name, args in BAD:
            out.append((name, args, await c.call_tool(name, args)))
        ok = await c.call_tool("get_implementation_history", {"path": "a.ts"})
        return out, ok
    out, ok = run_with(f)
    for name, args, r in out:
        assert r.is_error, (name, args)
        b = body(r)
        assert b["code"] == "INVALID_ARGUMENT" and b["hint"], (name, args, b)
    assert not ok.is_error


def test_unsupported_contract():
    async def f(c):
        return await c.call_tool("get_project_summary", {"contract": "2"})
    assert body(run_with(f))["code"] == "UNSUPPORTED_VERSION"


def test_error_mapping():
    async def f(c):
        return (await c.call_tool("retrieve_session", {"session_id": "MISSING"}),
                await c.call_tool("retrieve_session", {"session_id": "BOOM"}))
    r, r2 = run_with(f)
    assert r.is_error
    assert body(r) == {"code": "NOT_FOUND", "msg": "unknown session", "hint": "check id"}
    assert body(r2) == {"code": "INTERNAL", "msg": "Unexpected failure; no partial data returned"}
    assert "passwd" not in r2.content[0].text


def test_allow_list_single_and_multi():
    async def f(c):
        return (await c.call_tool("search_project_context", {"query": "x", "project": "p2"}),
                await c.call_tool("search_project_context", {"query": "x"}))
    forbidden, ok = run_with(f, ["p1"])
    assert body(forbidden)["code"] == "PROJECT_FORBIDDEN"
    assert body(ok)["args"]["project"] == "p1"

    async def g(c):
        return (await c.call_tool("search_project_context", {"query": "x"}),
                await c.call_tool("search_project_context", {"query": "x", "project": "b"}))
    missing, good = run_with(g, ["a", "b"])
    b = body(missing)
    assert b["code"] == "INVALID_ARGUMENT" and b["hint"] == "project"
    assert not good.is_error


def test_size_cap_trims():
    async def f(c):
        return await c.call_tool("search_project_context", {"query": "BIG"})
    r = run_with(f)
    assert not r.is_error
    assert len(r.content[0].text.encode()) <= MAX_RESPONSE_BYTES
    b = body(r)
    assert b["trunc"] is True and "next" not in b and 0 < len(b["items"]) < 100
    assert "response_capped" in b["warn"]


def test_cap_response_sections_and_md():
    s = cap_response({"sections": [{"name": "a", "items": [{"text": "y" * 600}] * 80}]})
    assert s["trunc"] is True
    assert len(json.dumps(s).encode()) <= MAX_RESPONSE_BYTES
    m = cap_response({"md": "line\n" * 20000})
    assert m["trunc"] is True
    assert len(json.dumps(m).encode()) <= MAX_RESPONSE_BYTES
    small = {"items": [1]}
    assert cap_response(small) is small


def test_end_to_end_stdio_stub():
    env = {**os.environ, "PYTHONPATH": SRC + os.pathsep + os.environ.get("PYTHONPATH", "")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "contextos.mcp_server", "--stub"], env=env)

    async def go():
        async with Client(params) as c:
            tools = (await c.list_tools()).tools
            r = await c.call_tool("compile_agent_context", {"task": "do thing", "format": "structured"})
            e = await c.call_tool("compile_agent_context", {"task": ""})
            return tools, r, e
    tools, r, e = asyncio.run(asyncio.wait_for(go(), 60))
    assert len(tools) == 8
    assert body(r)["tool"] == "compile_agent_context"
    assert body(e)["code"] == "INVALID_ARGUMENT"


def test_main_without_retrieval_or_db_exits_1(capsys):
    from contextos.mcp_server.__main__ import main
    with pytest.raises(SystemExit) as ei:
        main([])
    assert ei.value.code == 1
    assert "contextos-mcp" in capsys.readouterr().err
