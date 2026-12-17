"""Stream-level contract the ingest runner needs on top of the core SourceAdapter."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from contextos.core import Cursor, PullResult, SourceAdapter

__all__ = ["StreamCheck", "AdapterAnomaly", "StreamPullResult", "StreamAdapter", "IngestSource"]


@dataclass(frozen=True)
class StreamCheck:
    """Result of a cheap integrity check on one stream before pulling."""
    epoch: str               # current upstream identity (db / file identity)
    high_water: int          # max seq ever assigned (sqlite_sequence) or file size in bytes
    exists: bool             # stream (file) still exists
    mtime_ms: float | None


@dataclass(frozen=True)
class AdapterAnomaly:
    kind: Literal["parse_error", "schema_version_unknown"]
    details: dict[str, Any]


@dataclass
class StreamPullResult(PullResult):
    anomalies: list[AdapterAnomaly] = field(default_factory=list)


class StreamAdapter(SourceAdapter, Protocol):
    """One checkpointed stream (Context Mode events table, or one transcript jsonl file)."""
    stream_key: str
    cursor_kind: Literal["seq", "byte_offset"]

    def pull(self, since: Cursor | None, limit: int) -> StreamPullResult: ...
    def check(self) -> StreamCheck: ...
    def count_through(self, cursor: Cursor) -> int | None: ...   # None when not countable (jsonl)
    def missing_refs(self, refs: list[str]) -> list[str]: ...    # subset no longer upstream


class IngestSource(Protocol):
    """One adapter instance bound to one upstream location, made of one or more streams."""
    adapter: Literal["context-mode", "claude-transcript"]
    locator: str
    adapter_version: str

    def info(self) -> dict[str, Any]: ...
    def probe(self) -> dict[str, Any]: ...
    def streams(self) -> list[StreamAdapter]: ...
    def close(self) -> None: ...
