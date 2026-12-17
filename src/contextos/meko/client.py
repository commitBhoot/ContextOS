"""Connection to Meko's remote MCP server (streamable HTTP).

Built against Meko's public docs; not verified against the live service.
The API key is only ever placed in the Authorization header. Every error text
is scrubbed of it, and errors are raised without the underlying exception
chained, so request objects never reach a traceback.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

DEFAULT_URL = "https://mcp.mekodata.ai/mcp"

_USER_AGENT = "meko-mcp-installer/1.0"  # Meko's docs say to keep this value
_QUOTA_MARKER = "free_tier_limit_reached"
_LOCAL_HOSTS = {"localhost", "127.0.0.1"}
_TIMEOUT_SECONDS = 60.0
_DETAIL_LIMIT = 500


class MekoError(Exception):
    """A failure talking to Meko. ``code`` is CONFIG, AUTH, QUOTA, TRANSPORT or TOOL."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class MekoConfig:
    api_key: str = field(repr=False)
    datapack_id: str | None = None
    url: str = DEFAULT_URL

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "MekoConfig":
        env = os.environ if env is None else env
        api_key = env.get("MEKO_API_KEY", "").strip()
        if not api_key:
            raise MekoError("CONFIG", "MEKO_API_KEY is not set")
        # An invalid header value would be echoed back by the HTTP library.
        if not all("!" <= char <= "~" for char in api_key):
            raise MekoError("CONFIG", "MEKO_API_KEY contains spaces or non-printable characters")
        url = env.get("MEKO_MCP_URL", "").strip() or DEFAULT_URL
        _check_url(url, api_key)
        datapack_id = env.get("MEKO_DATAPACK_ID", "").strip() or None
        return cls(api_key=api_key, datapack_id=datapack_id, url=url)


def _check_url(url: str, api_key: str) -> None:
    # The URL is never quoted in these messages: it may hold a secret.
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # raises ValueError on a malformed port
        userinfo = parts.username is not None or parts.password is not None
    except ValueError:
        host, userinfo, parts = None, False, None
    if parts is None or not host:
        raise MekoError("CONFIG", "MEKO_MCP_URL is not a valid URL")
    if userinfo or api_key in url:
        raise MekoError("CONFIG", "MEKO_MCP_URL must not contain credentials")
    if parts.scheme != "https" and not (parts.scheme == "http" and host in _LOCAL_HOSTS):
        raise MekoError("CONFIG", "MEKO_MCP_URL must use https (http only for localhost)")


class ToolCaller(Protocol):
    async def list_tools(self) -> dict[str, dict]:
        """Tool name -> input JSON schema."""
        ...

    async def call(self, name: str, arguments: dict) -> dict:
        """Call a tool and return its parsed result."""
        ...


@dataclass
class _HttpFailure:
    """Last HTTP error seen. The MCP SDK drops the status code, so keep it here."""

    status: int | None = None
    body: str = ""

    def clear(self) -> None:
        self.status, self.body = None, ""

    async def record(self, response: Any) -> None:
        # 405 is a server declining the optional GET stream or session DELETE.
        if response.status_code < 400 or response.status_code == 405:
            return
        self.status = response.status_code
        try:
            await response.aread()
            self.body = response.text
        except Exception:
            self.body = ""


def _error(code: str, summary: str, detail: str, api_key: str) -> MekoError:
    # Scrub before truncating so a cut cannot leave part of the key behind.
    detail = detail.replace(api_key, "[key]").strip()[:_DETAIL_LIMIT]
    return MekoError(code, f"{summary}: {detail}" if detail else summary)


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


def _map_exception(
    exc: BaseException, failure: _HttpFailure, api_key: str, fallback: str
) -> MekoError:
    leaves = _leaves(exc)
    for leaf in leaves:
        if isinstance(leaf, MekoError):
            return leaf
    text = "; ".join(str(leaf) or type(leaf).__name__ for leaf in leaves)
    status = failure.status
    if _QUOTA_MARKER in text or _QUOTA_MARKER in failure.body:
        detail = failure.body if _QUOTA_MARKER in failure.body else text
        return _error("QUOTA", "Meko quota reached", detail, api_key)
    if status in (401, 403):
        return MekoError("AUTH", f"Meko rejected the API key (HTTP {status})")
    if status is not None:
        code = "TRANSPORT" if status >= 500 or status in (404, 408, 429) else fallback
        return _error(code, f"Meko request failed (HTTP {status})", text, api_key)
    return _error(fallback, "Meko request failed", text, api_key)


def _parse_result(result: Any, api_key: str) -> dict:
    text = "\n".join(
        block.text for block in result.content if getattr(block, "type", None) == "text"
    )
    structured = result.structured_content
    if result.is_error:
        detail = text or (json.dumps(structured) if structured is not None else "")
        if _QUOTA_MARKER in detail:
            raise _error("QUOTA", "Meko quota reached", detail, api_key)
        raise _error("TOOL", "Meko tool returned an error", detail, api_key)
    if structured is not None:
        parsed: Any = structured
    else:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
    if not isinstance(parsed, dict):
        parsed = {"text": text}
    # Quota can also arrive as a normal result carrying an `error` field.
    if parsed.get("error"):
        detail = json.dumps(parsed, default=str)
        if _QUOTA_MARKER in detail:
            raise _error("QUOTA", "Meko quota reached", detail, api_key)
    return parsed


class _SessionCaller:
    """ToolCaller over one MCP session. Calls are meant to be made one at a time."""

    def __init__(self, session: Any, failure: _HttpFailure, api_key: str) -> None:
        self._session = session
        self._failure = failure
        self._api_key = api_key

    async def list_tools(self) -> dict[str, dict]:
        from mcp import types

        tools: dict[str, dict] = {}
        params = None
        seen: set[str] = set()
        while True:
            page = await self._request(self._session.list_tools(params=params))
            tools.update({tool.name: tool.input_schema for tool in page.tools})
            cursor = page.next_cursor
            if not cursor or cursor in seen:
                return tools
            seen.add(cursor)
            params = types.PaginatedRequestParams(cursor=cursor)

    async def call(self, name: str, arguments: dict) -> dict:
        result = await self._request(self._session.call_tool(name, arguments))
        return _parse_result(result, self._api_key)

    async def _request(self, pending: Any) -> Any:
        from mcp import types
        from mcp.shared.exceptions import MCPError

        self._failure.clear()
        try:
            return await pending
        except Exception as exc:
            # A JSON-RPC error is the server refusing the call; anything else
            # (closed stream, timeout) is the connection.
            lost = (types.CONNECTION_CLOSED, types.REQUEST_TIMEOUT)
            answered = isinstance(exc, MCPError) and exc.error.code not in lost
            error = _map_exception(
                exc, self._failure, self._api_key, "TOOL" if answered else "TRANSPORT"
            )
        raise error  # outside `except`, so the original is not chained


@asynccontextmanager
async def connect(config: MekoConfig) -> AsyncIterator[ToolCaller]:
    """Open an initialized MCP session with Meko.

    Exceptions raised by the ``async with`` body pass through unchanged;
    connection failures are raised as ``MekoError``.
    """
    try:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
    except ImportError:
        httpx2 = None
    if httpx2 is None:
        raise MekoError("CONFIG", "The 'mcp' package is missing: pip install contextos[mcp]")

    failure = _HttpFailure()
    body_error: Exception | None = None
    body_done = False
    error: MekoError | None = None
    try:
        async with httpx2.AsyncClient(
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "User-Agent": _USER_AGENT,
            },
            timeout=httpx2.Timeout(_TIMEOUT_SECONDS),
            # Plain http is localhost only; never hand it to an environment proxy.
            trust_env=urlsplit(config.url).scheme == "https",
            event_hooks={"response": [failure.record]},
        ) as http_client:
            async with streamable_http_client(config.url, http_client=http_client) as streams:
                async with ClientSession(
                    *streams, read_timeout_seconds=_TIMEOUT_SECONDS
                ) as session:
                    await session.initialize()
                    failure.clear()
                    try:
                        yield _SessionCaller(session, failure, config.api_key)
                        body_done = True
                    except Exception as exc:
                        body_error = exc
                        raise
    except Exception as exc:
        # The SDK's task groups wrap exceptions; hand the body's own one back.
        # A failure while closing after a completed body is not worth raising.
        if body_error is None and not body_done:
            error = _map_exception(exc, failure, config.api_key, "TRANSPORT")
    if body_error is not None:
        raise body_error
    if error is not None:
        raise error


async def start_conversation(caller: ToolCaller, *, datapack_id: str | None) -> str:
    """Meko requires a conversation_id on memory calls; the fixed session_id reuses one conversation."""
    arguments = {"agent_id": "contextos", "session_id": "contextos-sync", "title": "ContextOS sync"}
    if datapack_id:
        arguments["datapack_id"] = datapack_id
    result = await caller.call("conversation_create", arguments)
    conversation_id = result.get("id")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise MekoError("TOOL", "conversation_create returned no id")
    return conversation_id
