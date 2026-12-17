"""Retrieval errors (docs/design/03-mcp-api.md 1.4). Body shape for MCP: {code, msg, hint?}."""
from __future__ import annotations

ERROR_CODES = (
    "INVALID_ARGUMENT", "PROJECT_NOT_FOUND", "PROJECT_FORBIDDEN", "UNKNOWN_PROJECT", "NOT_FOUND",
    "CURSOR_EXPIRED", "BUDGET_TOO_SMALL", "INDEX_NOT_READY", "UNSUPPORTED_VERSION", "INTERNAL",
)


class ContextError(Exception):
    def __init__(self, code: str, msg: str, hint: str | None = None) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.hint = hint

    def to_dict(self) -> dict:
        d = {"code": self.code, "msg": self.msg}
        if self.hint is not None:
            d["hint"] = self.hint
        return d

    def __str__(self) -> str:
        return f"{self.code}: {self.msg}"
