"""Live search of Meko memories (docs/design/09-meko.md).

Everything returned here is external, untrusted text. It is never written to the store.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .client import MekoError, ToolCaller

__all__ = ["Hit", "search"]


@dataclass(frozen=True)
class Hit:
    text: str
    score: float | None
    memory_id: str | None
    from_contextos: bool


def _hit(raw: Any) -> Hit:
    # Meko does not document the fields of a result, so accept the likely names.
    if not isinstance(raw, dict):
        return Hit(str(raw), None, None, False)
    text = next((raw[k] for k in ("memory", "text", "content") if isinstance(raw.get(k), str)), None)
    if text is None:
        text = json.dumps(raw, ensure_ascii=False, default=str)  # show it rather than drop it
    score = raw.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        score = None
    memory_id = next((raw[k] for k in ("memory_id", "id") if raw.get(k) is not None), None)
    metadata = raw.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = None
    return Hit(
        text=text,
        score=None if score is None else float(score),
        memory_id=None if memory_id is None else str(memory_id),
        from_contextos=isinstance(metadata, dict) and metadata.get("origin") == "contextos",
    )


async def search(
    caller: ToolCaller, query: str, *, datapack_id: str | None, conversation_id: str,
    limit: int = 10
) -> list[Hit]:
    """Return Meko's results in the order it ranked them. A failure raises ``MekoError``."""
    arguments: dict = {"query": query, "conversation_id": conversation_id, "limit": limit}
    if datapack_id:
        arguments["datapack_id"] = datapack_id
    result = await caller.call("memory_search", arguments)
    if result.get("error"):
        raise MekoError("TOOL", "Meko search failed (the response carried an error)")
    results = result.get("results")
    if not isinstance(results, list):
        # Not the documented shape: do not report it as "no results".
        raise MekoError("TOOL", "Meko search response has no 'results' list")
    return [_hit(raw) for raw in results]
