"""compile_log: the only write the foreground path performs."""
from __future__ import annotations

import sqlite3

from contextos.core.tokens import ESTIMATOR

from .util import jdumps, redact_args

TOOL_NAMES = (
    "search_project_context", "retrieve_session", "get_project_summary", "get_architecture_decisions",
    "get_implementation_history", "get_related_sessions", "get_recent_changes", "compile_agent_context",
)

_UNSET = object()


def write_compile_log(db: sqlite3.Connection, *, project_id: int, tool: str, status: str, now: float, args=None,
                      caller: str | None = None, route=_UNSET, budget: int | None = None, out_tokens: int | None = None,
                      included: list | None = None, nbytes: int | None = None, latency_ms: float | None = None) -> int:
    cur = db.execute(
        """INSERT INTO compile_log(project_id, tool, caller, request, route, budget_tokens, output_tokens_est, estimator,
      included, result_bytes, latency_ms, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [project_id, tool, caller, redact_args(args), None if route is _UNSET or route is None else jdumps(route),
         budget if budget and budget > 0 else None, out_tokens, None if out_tokens is None else ESTIMATOR,
         jdumps(included) if included is not None else None, nbytes, latency_ms, status, now])
    return int(cur.lastrowid)


def update_compile_log(db: sqlite3.Connection, log_id: int, *, out_tokens: int, nbytes: int, latency_ms: float) -> None:
    db.execute("UPDATE compile_log SET output_tokens_est = ?, estimator = ?, result_bytes = ?, latency_ms = ? WHERE id = ?",
               [out_tokens, ESTIMATOR, nbytes, latency_ms, log_id])
