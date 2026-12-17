"""Shared seeding helpers for classify tests."""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field

from contextos.core import open_db

_UNSET = object()


@dataclass
class Fx:
    kind: str
    body: str
    role: object = _UNSET  # _UNSET -> default by kind; None -> NULL
    tool: str | None = None
    path: str | None = None
    labels: tuple[str, ...] = ()
    session: int = 0


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


@dataclass
class Ctx:
    db: sqlite3.Connection
    project_id: int
    source_id: int
    session_ids: list[int]
    next_seq: int = field(default=1)


def seed() -> Ctx:
    db = open_db(":memory:")
    pid = db.execute("INSERT INTO project(project_key,name,created_at) VALUES ('pk','p',1)").lastrowid
    sid = db.execute("INSERT INTO source(project_id,adapter,locator,adapter_version,created_at) "
                     "VALUES (?, 'context-mode','/x','1',1)", (pid,)).lastrowid
    sessions = [db.execute("INSERT INTO session(project_id,source_id,external_session_id) VALUES (?,?,?)",
                           (pid, sid, f"sess-{i}")).lastrowid for i in range(3)]
    return Ctx(db, pid, sid, sessions)


_DEFAULT_ROLE = {"prompt": "user", "assistant": "assistant", "tool_call": "tool", "tool_result": "tool",
                 "decision": "user"}


def add_record(ctx: Ctx, kind: str, body: str, *, role: object = _UNSET, tool: str | None = None,
               path: str | None = None, session: int = 0, at: int | None = None) -> int:
    seq = ctx.next_seq
    ctx.next_seq += 1
    r = _DEFAULT_ROLE.get(kind) if role is _UNSET else role
    cur = ctx.db.execute(
        """INSERT INTO source_record(project_id,source_id,session_id,source_ref,source_seq,kind,role,tool,path,occurred_at,
             ingested_at,content_hash,body_redacted,redacted_hash,byte_len,redaction_ruleset)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'test-v1')""",
        (ctx.project_id, ctx.source_id, ctx.session_ids[session], f"events:{seq}", seq, kind, r, tool, path,
         at if at is not None else 1_700_000_000_000 + seq * 1000, 1_700_000_000_000, sha(f"orig{seq}{body}"),
         body, sha(body), len(body)))
    return cur.lastrowid


def count(db: sqlite3.Connection, sql: str, *args) -> int:
    return db.execute(sql, args).fetchone()[0]
