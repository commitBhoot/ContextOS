"""Test-only stub service.

Special inputs (query/task/session_id): "BIG" -> oversized response, "MISSING" -> NOT_FOUND,
"BOOM" -> unexpected exception with an internal-looking message.
"""
from __future__ import annotations

from typing import Callable

from .schemas import TOOL_NAMES
from .service_types import ContextService, Json, ToolError


def _make(name: str) -> Callable[[Json], Json]:
    tok = {"used": 10, "budget": 1500, "est": True}

    def call(args: Json) -> Json:
        key = str(args.get("query") or args.get("task") or args.get("session_id") or "")
        if key == "MISSING":
            raise ToolError("NOT_FOUND", "unknown session", "check id")
        if key == "BOOM":
            raise RuntimeError("secret internal detail /etc/passwd")
        if key == "BIG":
            items = [{"id": f"it_{i}", "tier": "extracted", "cat": ["general"], "score": 0.5,
                      "ref": f"cm:a:seq={i}", "ts": "2026-12-10T09:14:00Z", "text": "x" * 600}
                     for i in range(100)]
            return {"v": "1", "items": items, "next": "c_1", "tok": tok}
        return {"v": "1", "tool": name, "args": args, "items": [], "tok": tok}

    return call


class StubService:
    pass


def create_stub_service() -> ContextService:
    svc = StubService()
    for n in TOOL_NAMES:
        setattr(svc, n, _make(n))
    return svc  # type: ignore[return-value]
