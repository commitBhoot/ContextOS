"""Push extracted ContextOS items to Meko as memories (docs/design/09-meko.md).

Only title and body leave the machine, both passed through ``redact()`` again. A sidecar
ledger records what was sent, because ``memory_add`` has no duplicate check.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ..ingest.redact import redact
from .client import MekoError, ToolCaller

__all__ = ["Memory", "Ledger", "PushResult", "pending", "push"]

# TOOL is specific to one memory; these would hit every following one too.
_STOP_CODES = frozenset({"CONFIG", "AUTH", "QUOTA", "TRANSPORT"})


@dataclass(frozen=True)
class Memory:
    item_id: int
    key: str
    kind: str
    text: str
    metadata: dict[str, str]


@dataclass(frozen=True)
class PushResult:
    sent: int
    failed: int
    stopped: str | None


class Ledger:
    """Sidecar SQLite file of sent keys, per datapack. Separate from the store."""

    def __init__(self, path: str | Path) -> None:
        self._db = sqlite3.connect(str(path), isolation_level=None)  # each add is durable
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS sent ("
            "datapack_id TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY (key, datapack_id))"
        )

    def has(self, datapack_id: str | None, key: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM sent WHERE key = ? AND datapack_id = ?", (key, datapack_id or "")
        ).fetchone() is not None

    def has_key(self, key: str) -> bool:
        """True if the key was sent to any datapack (``pending`` is not told which one)."""
        return self._db.execute("SELECT 1 FROM sent WHERE key = ?", (key,)).fetchone() is not None

    def add(self, datapack_id: str | None, key: str) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO sent (datapack_id, key) VALUES (?, ?)", (datapack_id or "", key)
        )

    def close(self) -> None:
        self._db.close()


def _project(db: sqlite3.Connection, project: str) -> tuple[int, str] | None:
    """Resolve to exactly one project: by project_key first, else by (non-unique) name."""
    rows = db.execute(
        "SELECT id, project_key FROM project WHERE project_key = ?", (project,)
    ).fetchall()
    if not rows:
        rows = db.execute(
            "SELECT id, project_key FROM project WHERE name = ?", (project,)
        ).fetchall()
    if len(rows) > 1:
        raise MekoError("CONFIG", f"project name {project!r} is ambiguous; pass its project_key")
    return (rows[0][0], rows[0][1]) if rows else None


# "implementation" items are mostly whole tool payloads, so they are sent only on request.
DEFAULT_KINDS = ("decision", "constraint", "dependency", "fact", "issue")

# Home directories (also JSON-escaped, so one or two separators) and e-mail addresses.
_HOME = re.compile(
    r"""(?:\b[A-Za-z]:(?:\\{1,2}|/)Users|(?<![\w.])/(?:home|Users))(?:\\{1,2}|/)[^\\/\s"'`<>|:]+""", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")


def scrub(text: str) -> str:
    """Redact secrets, then hide the user's home directory and e-mail addresses."""
    return _EMAIL.sub("[email]", _HOME.sub("~", redact(text).body))


def pending(db: sqlite3.Connection, ledger: Ledger, project: str, limit: int,
            datapack_id: str | None = None, *, kinds: Iterable[str] | None = None,
            ids: Iterable[int] | None = None) -> list[Memory]:
    """Up to ``limit`` open items of one project that have not been sent, newest first."""
    found = _project(db, project)
    if found is None or limit <= 0:
        return []
    project_id, project_key = found
    rows = db.execute(
        "SELECT id, kind, tier, title, body, dedupe_key FROM item "
        "WHERE project_id = ? AND status = 'open' ORDER BY last_seen_at DESC, id",
        (project_id,),
    )
    wanted = set(ids) if ids else None
    allowed = set(kinds or DEFAULT_KINDS)
    seen: set[str] = set()
    memories: list[Memory] = []
    for item_id, kind, tier, title, body, dedupe_key in rows:
        key = hashlib.sha256((project_key + dedupe_key).encode("utf-8")).hexdigest()
        # Explicit ids are the user's own pick, so the kind filter does not apply to them.
        if (item_id not in wanted) if wanted is not None else (kind not in allowed):
            continue
        if ledger.has(datapack_id, key) if datapack_id else ledger.has_key(key):
            continue
        text = scrub(title)
        # The body often repeats the title; do not send the same words twice.
        if body and body.strip() != title.strip():
            text += "\n\n" + scrub(body)
        same = " ".join(text.split()).casefold()
        if same in seen:
            continue
        seen.add(same)
        metadata = {"origin": "contextos", "item_key": key, "kind": kind, "tier": tier}
        memories.append(Memory(item_id, key, kind, text, metadata))
        if len(memories) == limit:
            break
    return memories


async def push(
    caller: ToolCaller,
    memories: Iterable[Memory],
    ledger: Ledger,
    *,
    datapack_id: str | None,
    conversation_id: str,
    agent_id: str = "contextos",
) -> PushResult:
    """Send each memory once. No retries; a key is recorded only after a successful call."""
    sent = failed = 0
    for memory in memories:
        if ledger.has(datapack_id, memory.key):
            continue
        arguments: dict = {
            "text": memory.text,
            "conversation_id": conversation_id,
            "agent_id": agent_id,
            "metadata": json.dumps(memory.metadata),  # Meko takes a JSON string
        }
        if datapack_id:
            arguments["datapack_id"] = datapack_id
        try:
            result = await caller.call("memory_add", arguments)
            if result.get("error"):
                raise MekoError("TOOL", "memory_add returned an error")
        except MekoError as exc:
            failed += 1
            if exc.code in _STOP_CODES:
                return PushResult(sent, failed, exc.code)
            continue
        ledger.add(datapack_id, memory.key)
        sent += 1
    return PushResult(sent, failed, None)
