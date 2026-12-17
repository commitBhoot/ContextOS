"""Tests for the Meko client. The only network used is a fake server on 127.0.0.1."""

import asyncio
import json
import socket
import threading
import time
import traceback
from contextlib import contextmanager

import pytest

from contextos.meko import client as meko
from contextos.meko.client import DEFAULT_URL, MekoConfig, MekoError, connect

KEY = "mko_tkn_FAKE_test_only_1234567890"


def config_for(url, key=KEY):
    return MekoConfig.from_env({"MEKO_API_KEY": key, "MEKO_MCP_URL": url})


def assert_no_key(error):
    rendered = "".join(traceback.format_exception(error)) + repr(error)
    assert KEY not in rendered


# --- config -----------------------------------------------------------------


def test_config_defaults_and_optionals():
    config = MekoConfig.from_env({"MEKO_API_KEY": KEY})
    assert (config.url, config.datapack_id) == (DEFAULT_URL, None)
    config = MekoConfig.from_env({"MEKO_API_KEY": KEY, "MEKO_DATAPACK_ID": "dp1"})
    assert config.datapack_id == "dp1"
    assert KEY not in repr(config) and KEY not in str(config)


def test_config_reads_process_environment(monkeypatch):
    monkeypatch.setenv("MEKO_API_KEY", KEY)
    monkeypatch.delenv("MEKO_MCP_URL", raising=False)
    assert MekoConfig.from_env().api_key == KEY


@pytest.mark.parametrize("url", ["https://example.test/mcp", "http://localhost:1/mcp",
                                 "http://127.0.0.1:8000/mcp"])
def test_config_accepts_url(url):
    assert config_for(url).url == url


@pytest.mark.parametrize("url", [
    "http://example.test/mcp",
    "http://localhost.example.test/mcp",
    "ftp://localhost/mcp",
    "not a url",
    "https://",
    "https://localhost:notaport/mcp",
    "https://user:pw@example.test/mcp",
    f"https://example.test/mcp?key={KEY}",
])
def test_config_rejects_url(url):
    with pytest.raises(MekoError) as info:
        config_for(url)
    assert info.value.code == "CONFIG"
    assert_no_key(info.value)


@pytest.mark.parametrize("env", [{}, {"MEKO_API_KEY": "  "},
                                 {"MEKO_API_KEY": KEY + "\nX: y"},
                                 {"MEKO_API_KEY": KEY + "é"}])
def test_config_rejects_bad_key(env):
    with pytest.raises(MekoError) as info:
        MekoConfig.from_env(env)
    assert info.value.code == "CONFIG"
    assert_no_key(info.value)


# --- fake server ------------------------------------------------------------


class FakeMeko:
    """Minimal ASGI MCP endpoint answering with plain JSON."""

    def __init__(self):
        self.headers = []
        self.reject = None  # (status, body, rpc method or None for all)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        body = b""
        while True:
            event = await receive()
            body += event.get("body", b"")
            if not event.get("more_body"):
                break
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        self.headers.append(headers)
        if scope["method"] != "POST":
            return await self._reply(send, 405, "")
        message = json.loads(body)
        method = message.get("method")
        if self.reject and self.reject[2] in (None, method):
            return await self._reply(send, self.reject[0], self.reject[1])
        if "id" not in message:
            return await self._reply(send, 202, "")
        answer = self._answer(method, message.get("params") or {})
        payload = {"jsonrpc": "2.0", "id": message["id"], **answer}
        await self._reply(send, 200, json.dumps(payload))

    async def _reply(self, send, status, body):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body.encode()})

    def _answer(self, method, params):
        if method == "initialize":
            return {"result": {"protocolVersion": params["protocolVersion"],
                               "capabilities": {"tools": {}},
                               "serverInfo": {"name": "fake", "version": "0"}}}
        if method == "tools/list":
            second = params.get("cursor") == "2"
            name = "memory_search" if second else "memory_add"
            result = {"tools": [{"name": name, "inputSchema": {
                "type": "object", "properties": {"text": {"type": "string"}}}}]}
            if not second:
                result["nextCursor"] = "2"
            return {"result": result}
        if method == "tools/call":
            return self._call(params["name"], params.get("arguments") or {})
        return {"error": {"code": -32601, "message": "Method not found"}}

    def _call(self, name, arguments):
        def result(text, **extra):
            return {"result": {"content": [{"type": "text", "text": text}], **extra}}

        if name == "structured":
            return result("ignored", structuredContent={"results": [], "echo": arguments})
        if name == "json":
            return result('{"id": "m1"}')
        if name == "plain":
            return result("saved")
        if name == "list":
            return result("[1, 2]")
        if name == "fails":
            return result(f"bad argument, saw {KEY}", isError=True)
        if name == "quota":
            return result('{"code": "free_tier_limit_reached", "metric_name": "adds"}',
                          isError=True)
        if name == "quota_field":
            return result('{"results": [], "error": "free_tier_limit_reached"}')
        if name == "search_error":
            return result('{"results": [], "error": "backend down"}')
        return {"error": {"code": -32602, "message": f"Unknown tool {name} {KEY}"}}


@contextmanager
def serve(app):
    uvicorn = pytest.importorskip("uvicorn")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "fake server did not start"
            time.sleep(0.01)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


@pytest.fixture
def fake():
    pytest.importorskip("mcp")
    app = FakeMeko()
    with serve(app) as url:
        app.url = url
        yield app


def run(fake, action):
    async def main():
        async with connect(config_for(fake.url)) as caller:
            return await action(caller)

    return asyncio.run(asyncio.wait_for(main(), 30))


def run_error(fake, action):
    with pytest.raises(MekoError) as info:
        run(fake, action)
    assert_no_key(info.value)
    return info.value


# --- session ----------------------------------------------------------------


def test_list_tools_follows_pages_and_sends_headers(fake):
    tools = run(fake, lambda c: c.list_tools())
    assert set(tools) == {"memory_add", "memory_search"}
    assert tools["memory_add"]["properties"] == {"text": {"type": "string"}}
    for headers in fake.headers:
        assert headers["authorization"] == f"Bearer {KEY}"
        assert headers["user-agent"] == "meko-mcp-installer/1.0"


@pytest.mark.parametrize("tool, expected", [
    ("structured", {"results": [], "echo": {"q": 1}}),
    ("json", {"id": "m1"}),
    ("plain", {"text": "saved"}),
    ("list", {"text": "[1, 2]"}),
    ("search_error", {"results": [], "error": "backend down"}),
])
def test_call_parses_result(fake, tool, expected):
    assert run(fake, lambda c: c.call(tool, {"q": 1})) == expected


@pytest.mark.parametrize("tool, code", [
    ("fails", "TOOL"),
    ("quota", "QUOTA"),
    ("quota_field", "QUOTA"),
    ("nope", "TOOL"),
])
def test_call_errors(fake, tool, code):
    assert run_error(fake, lambda c: c.call(tool, {})).code == code


@pytest.mark.parametrize("status, body, code", [
    (401, f"invalid token {KEY}", "AUTH"),
    (403, "{}", "AUTH"),
    (429, '{"error": "free_tier_limit_reached", "resets_at": null}', "QUOTA"),
    (403, '{"error": "free_tier_limit_reached"}', "QUOTA"),
    (500, f"boom {KEY}", "TRANSPORT"),
])
@pytest.mark.parametrize("method", [None, "tools/call"])
def test_http_errors(fake, status, body, code, method):
    fake.reject = (status, body, method)  # None: fails while connecting
    assert run_error(fake, lambda c: c.call("json", {})).code == code


def test_session_survives_a_tool_error(fake):
    async def action(caller):
        with pytest.raises(MekoError):
            await caller.call("fails", {})
        return await caller.call("json", {})

    assert run(fake, action) == {"id": "m1"}


def test_body_exception_passes_through(fake):
    async def action(caller):
        raise KeyError("mine")

    with pytest.raises(KeyError, match="mine"):
        run(fake, action)


def test_unreachable_server_is_transport(monkeypatch):
    pytest.importorskip("mcp")
    monkeypatch.setattr(meko, "_TIMEOUT_SECONDS", 3.0)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))  # bound but not listening: connection refused
    try:
        fake = FakeMeko()
        fake.url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        assert run_error(fake, lambda c: c.list_tools()).code == "TRANSPORT"
    finally:
        sock.close()
