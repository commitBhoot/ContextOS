"""Contract between the ingest core and source adapters (docs/design/01-architecture.md section 2)."""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Kind = Literal["prompt", "assistant", "tool_call", "tool_result", "edit", "cmd", "toolerr",
               "decision", "index", "cost", "system", "other"]
Role = Literal["user", "assistant", "tool", "system"]


@dataclass(frozen=True)
class Cursor:
    value: str
    source_epoch: str


@dataclass
class RawRecord:
    source_ref: str                 # stable id within the source, e.g. 'events:42' or '<rel path>#<uuid>'
    stream_key: str                 # '' for context-mode; relative jsonl path for transcripts
    source_seq: int | None
    kind: Kind
    role: Role | None
    tool: str | None
    path: str | None
    turn: int | None
    parent_ref: str | None
    occurred_at: int                # epoch ms
    session_key: str                # upstream session id
    project_hint: str | None        # git common dir / cwd / context-mode projectKey
    body: str                       # ORIGINAL body; core redacts before storing
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class PullResult:
    records: list[RawRecord]
    next: Cursor
    exhausted: bool


class SourceAdapter(Protocol):
    def info(self) -> dict[str, Any]: ...
    def probe(self) -> dict[str, Any]: ...                      # never raises; {'ok': bool, 'reason': str|None}
    def changed(self, since: Cursor | None) -> bool: ...        # cheap change check
    def pull(self, since: Cursor | None, limit: int) -> PullResult: ...
