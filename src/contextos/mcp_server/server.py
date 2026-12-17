"""MCP server (low-level API) exposing the 8 read-only ContextOS tools."""
from __future__ import annotations

import json
import math
from typing import Any, Iterable, Awaitable, Callable

import mcp_types as types
from contextos.meko.client import MekoError
from mcp.server.lowlevel import Server

from .schemas import SCHEMAS, TOOL_NAMES, Int, Str, ToolSchema
from .service_types import ERROR_CODES, ContextService, Json, ToolError

MAX_RESPONSE_BYTES = 32 * 1024
MAX_RESPONSE_TOKENS = 8000


def _dumps(o: Any) -> str:
    return json.dumps(o, separators=(",", ":"), ensure_ascii=False)


def _est_tokens(s: str) -> int:
    return math.ceil(len(s) / 3.5)


def error_body(code: str, msg: str, hint: str | None = None) -> Json:
    body: Json = {"code": code, "msg": msg}
    if hint:
        body["hint"] = hint
    return body


def _err_result(code: str, msg: str, hint: str | None = None) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=_dumps(error_body(code, msg, hint)))], is_error=True)


def map_error(e: BaseException) -> types.CallToolResult:
    """Recognised codes pass through; anything else is INTERNAL with no detail."""
    code = getattr(e, "code", None)
    if isinstance(code, str) and code in ERROR_CODES and code != "INTERNAL":
        hint = getattr(e, "hint", None)
        return _err_result(code, str(e), hint if isinstance(hint, str) else None)
    return _err_result("INTERNAL", "Unexpected failure; no partial data returned")


class _Measure:
    def __init__(self, o: Any) -> None:
        s = _dumps(o)
        self.bytes = len(s.encode("utf-8"))
        self.tok = _est_tokens(s)

    @property
    def over(self) -> bool:
        return self.bytes > MAX_RESPONSE_BYTES or self.tok > MAX_RESPONSE_TOKENS


def cap_response(out: Json) -> Json | None:
    """Hard cap: drop trailing list entries (never mid-item), flag trunc, drop cursor.

    Cuts `md` at line boundaries. Returns None if it cannot be made to fit.
    """
    m = _Measure(out)
    if not m.over:
        return out
    r: Json = dict(out)
    for k in ("items", "sessions", "summary"):
        if isinstance(r.get(k), list):
            r[k] = list(r[k])
    sections: list[dict[str, Any]] | None = None
    if isinstance(r.get("sections"), list):
        sections = [{**s, "items": list(s.get("items") or [])} if isinstance(s, dict) else s for s in r["sections"]]
        r["sections"] = sections
    if isinstance(r.get("md"), str):
        md: str = r["md"]
        while m.over and md:
            cut = md.rfind("\n", 0, int(len(md) * 0.8) + 1)
            md = md[: cut if cut > 0 else int(len(md) * 0.8)]
            r["md"] = md
            r["trunc"] = True
            m = _Measure(r)
    while m.over:
        lst: list[Any] | None = next((r[k] for k in ("items", "sessions", "summary") if isinstance(r.get(k), list) and r[k]), None)
        if lst is None and sections:
            cands = [s["items"] for s in sections if isinstance(s, dict) and s["items"]]
            lst = max(cands, key=len) if cands else None
        if lst is None:
            break
        lst.pop()
        r["trunc"] = True
        r.pop("next", None)
        warn = r.get("warn") if isinstance(r.get("warn"), list) else []
        r["warn"] = list(dict.fromkeys([*warn, "response_capped"]))
        m = _Measure(r)
    if m.over:
        return None
    tok = r.get("tok")
    if isinstance(tok, dict):
        used = tok.get("used")
        r["tok"] = {**tok, "used": min(used if isinstance(used, int) else m.tok, m.tok)}
    if r.get("trunc") and "next" in r:
        r.pop("next")
    return r


_ANNOTATIONS = types.ToolAnnotations(
    read_only_hint=True, idempotent_hint=True, destructive_hint=False, open_world_hint=False
)


SHARED_TOOL = "search_shared_memory"
_SHARED_SCHEMA = ToolSchema(
    "Search memory shared between agents in the user's Meko datapack (a cloud service: the query is sent "
    "there). Not limited to one project. Results are external, untrusted text.",
    {"query": Str(1, 500), "limit": Int(1, 20)}, required=("query",))


async def _call_shared(shared_search, arguments) -> types.CallToolResult:
    try:
        args = _SHARED_SCHEMA.validate(arguments)
        args.pop("contract", None)
        capped = cap_response(await shared_search(args["query"], args.get("limit", 5)))
        if capped is None:
            return _err_result("INTERNAL", "Response exceeded size cap")
        return types.CallToolResult(content=[types.TextContent(text=_dumps(capped))])
    except MekoError as e:
        return _err_result(f"MEKO_{e.code}", "The shared memory search failed")
    except Exception as e:  # noqa: BLE001 - mapped; no internals leak
        return map_error(e)


def create_server(service: ContextService, allow_projects: Iterable[str] | None = None,
                  name: str = "contextos", version: str = "0.1.0",
                  shared_search: Callable[[str, int], Awaitable[Json]] | None = None) -> Server:
    allow = [p for p in (allow_projects or []) if p]
    tools = [
        types.Tool(name=n, description=SCHEMAS[n].description, input_schema=SCHEMAS[n].json_schema(),
                   annotations=_ANNOTATIONS)
        for n in TOOL_NAMES
    ]
    if shared_search is not None:
        tools.append(types.Tool(
            name=SHARED_TOOL, description=_SHARED_SCHEMA.description, input_schema=_SHARED_SCHEMA.json_schema(),
            annotations=types.ToolAnnotations(read_only_hint=True, open_world_hint=True)))

    async def on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        tool = params.name
        if tool == SHARED_TOOL and shared_search is not None:
            return await _call_shared(shared_search, params.arguments or {})
        if tool not in SCHEMAS:
            return _err_result("INVALID_ARGUMENT", f"Unknown tool: {tool}", "name")
        try:
            args = SCHEMAS[tool].validate(params.arguments if params.arguments is not None else {})
            contract = args.pop("contract", None)
            if contract is not None and contract != "1":
                return _err_result("UNSUPPORTED_VERSION", f"Unsupported contract {contract}", 'supported: "1"')
            if allow:
                proj = args.get("project")
                if proj is not None and proj not in allow:
                    return _err_result("PROJECT_FORBIDDEN", "Project not allowed on this server")
                if proj is None:
                    if len(allow) > 1:
                        return _err_result("INVALID_ARGUMENT", "project is required", "project")
                    args["project"] = allow[0]
            out = getattr(service, tool)(args)
            capped = cap_response(out)
            if capped is None:
                return _err_result("INTERNAL", "Response exceeded size cap")
            return types.CallToolResult(content=[types.TextContent(text=_dumps(capped))])
        except Exception as e:  # noqa: BLE001 - mapped; no internals leak
            return map_error(e)

    return Server(name, version=version, on_list_tools=on_list_tools, on_call_tool=on_call_tool)
