"""Fixtures for the ingest tests: synthetic Context Mode DBs and Claude Code transcript lines."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def create_context_mode_db(path: Path, user_version: int = 11) -> sqlite3.Connection:
    """Synthetic Context Mode DB mirroring the observed user_version 11 events schema."""
    db = sqlite3.connect(str(path), isolation_level=None)
    db.executescript(f"""
        CREATE TABLE events (
          seq            INTEGER PRIMARY KEY AUTOINCREMENT,
          session_id     TEXT NOT NULL,
          worktree       TEXT NOT NULL,
          agent          TEXT NOT NULL,
          kind           TEXT NOT NULL,
          tool           TEXT,
          key            TEXT,
          path           TEXT,
          ok             INTEGER,
          exit_code      INTEGER,
          bytes          INTEGER,
          body           TEXT,
          turn           INTEGER NOT NULL,
          sandbox_bytes  INTEGER NOT NULL DEFAULT 0,
          returned_bytes INTEGER NOT NULL DEFAULT 0,
          created_at     INTEGER NOT NULL,
          accessed_at    INTEGER NOT NULL,
          subagent TEXT, call_id TEXT);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        PRAGMA user_version = {int(user_version)};
    """)
    return db


_tick = 1_797_000_000_000


def add_event(db: sqlite3.Connection, *, session: str = "sess-1", kind: str = "prompt", tool: str | None = None,
              key: str | None = None, path: str | None = None, body: str | None = None, turn: int = 0) -> int:
    global _tick
    _tick += 1000
    cur = db.execute(
        """INSERT INTO events(session_id, worktree, agent, kind, tool, key, path, ok, body, turn, created_at, accessed_at)
           VALUES (?, ?, 'claude-code', ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
        (session, "C:/work/proj", kind, tool, key, path, body if body is not None else f"body {_tick}", turn,
         _tick, _tick))
    return int(cur.lastrowid)


def transcript_line(o: dict[str, Any]) -> str:
    return json.dumps(o, separators=(",", ":"), ensure_ascii=False) + "\n"


_line_tick = int(datetime(2026, 12, 15, 8, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def user_line(uuid: str, parent: str | None, content: Any, session: str = "tsess-1") -> str:
    global _line_tick
    _line_tick += 1000
    return transcript_line({"parentUuid": parent, "isSidechain": False, "type": "user",
                            "message": {"role": "user", "content": content}, "uuid": uuid,
                            "timestamp": _iso(_line_tick), "cwd": "C:/work/proj", "sessionId": session,
                            "gitBranch": "main", "version": "2.1.0"})


def assistant_line(uuid: str, parent: str | None, content: list[Any], session: str = "tsess-1") -> str:
    global _line_tick
    _line_tick += 1000
    return transcript_line({"parentUuid": parent, "isSidechain": False, "type": "assistant",
                            "message": {"model": "claude-x", "id": "msg_" + uuid, "type": "message",
                                        "role": "assistant", "content": content},
                            "uuid": uuid, "timestamp": _iso(_line_tick), "cwd": "C:/work/proj",
                            "sessionId": session, "gitBranch": "main"})
