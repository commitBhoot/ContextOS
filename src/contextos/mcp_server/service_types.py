"""Interface the MCP layer depends on. contextos.retrieval.create_service(db) implements it.

Each method takes the validated args dict and returns the JSON output shape from
docs/design/03-mcp-api.md. Failures: raise an exception carrying a string ``code``
(one of ERROR_CODES) and optionally a string ``hint``.
"""
from __future__ import annotations

from typing import Any, Protocol

Json = dict[str, Any]

ERROR_CODES: tuple[str, ...] = (
    "INVALID_ARGUMENT", "PROJECT_NOT_FOUND", "PROJECT_FORBIDDEN", "NOT_FOUND", "CURSOR_EXPIRED",
    "BUDGET_TOO_SMALL", "INDEX_NOT_READY", "UNSUPPORTED_VERSION", "INTERNAL",
)


class ToolError(Exception):
    """Error with a contract code; the message becomes `msg`, `hint` is optional."""

    def __init__(self, code: str, msg: str, hint: str | None = None) -> None:
        super().__init__(msg)
        self.code = code
        self.hint = hint


class ContextService(Protocol):
    def search_project_context(self, args: Json) -> Json: ...
    def retrieve_session(self, args: Json) -> Json: ...
    def get_project_summary(self, args: Json) -> Json: ...
    def get_architecture_decisions(self, args: Json) -> Json: ...
    def get_implementation_history(self, args: Json) -> Json: ...
    def get_related_sessions(self, args: Json) -> Json: ...
    def get_recent_changes(self, args: Json) -> Json: ...
    def compile_agent_context(self, args: Json) -> Json: ...
