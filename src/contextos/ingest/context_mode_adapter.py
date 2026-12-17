"""Source adapter #1: Context Mode session DB (~/.context-mode/projects/<key>/context.db).

Strictly read-only. Cursor = events.seq; source_epoch = DB file identity.
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
from typing import Any

from contextos.core import Cursor, RawRecord, open_readonly

from ._jsutil import js_string, to_number
from .contracts import StreamCheck, StreamPullResult
from .origin import apply_origin

__all__ = ["CONTEXT_MODE_MAX_SCHEMA", "CONTEXT_MODE_MIN_SCHEMA", "CONTEXT_MODE_ADAPTER_VERSION",
           "file_identity", "ContextModeAdapter"]

CONTEXT_MODE_MAX_SCHEMA = 11
CONTEXT_MODE_MIN_SCHEMA = 1
CONTEXT_MODE_ADAPTER_VERSION = "context-mode-adapter/2"

_REQUIRED_COLS = ["seq", "session_id", "kind", "body", "created_at"]
_OPTIONAL_COLS = ["worktree", "agent", "tool", "key", "path", "ok", "exit_code", "bytes", "turn", "subagent", "call_id"]
_META_COLS = ["agent", "worktree", "key", "ok", "exit_code", "bytes", "subagent", "call_id"]

_KIND_MAP: dict[str, tuple[str, str]] = {
    "prompt": ("prompt", "user"),
    "edit": ("edit", "tool"),
    "cmd": ("cmd", "tool"),
    "toolerr": ("toolerr", "tool"),
    "index": ("index", "tool"),
    "cost": ("cost", "system"),
    "decision": ("decision", "user"),
}

_EVENTS_REF = re.compile(r"^events:(\d+)$")


def file_identity(path: str | os.PathLike[str]) -> str:
    """File identity: changes when the DB file is deleted and recreated (inode / file index + birth time)."""
    st = os.stat(path)
    birth = getattr(st, "st_birthtime_ns", None)
    if birth is None:
        birth = st.st_ctime_ns if os.name == "nt" else 0
    return f"ino:{st.st_ino}:birth:{birth}"


def _mtime_ms(path: str) -> float:
    return os.stat(path).st_mtime_ns / 1_000_000


class ContextModeAdapter:
    """Both the IngestSource and its single StreamAdapter (stream_key '')."""

    adapter = "context-mode"
    adapter_version = CONTEXT_MODE_ADAPTER_VERSION
    stream_key = ""
    cursor_kind = "seq"

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self.locator = os.fspath(db_path)
        self._db: sqlite3.Connection | None = None
        self._cols: list[str] = []
        self._schema_version: int | None = None

    def info(self) -> dict[str, Any]:
        return {"name": "Context Mode", "kind": "context-mode", "upstream_schema_version": self._schema_version}

    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            p = self.probe()
            if not p["ok"]:
                raise RuntimeError(f"context-mode probe failed: {p.get('reason')}")
        assert self._db is not None
        return self._db

    def probe(self) -> dict[str, Any]:
        try:
            if not os.path.exists(self.locator):
                return {"ok": False, "reason": "NOT_FOUND"}
            if self._db is None:
                self._db = open_readonly(self.locator)
            v = int(self._db.execute("PRAGMA user_version").fetchone()[0])
            self._schema_version = v
            if v > CONTEXT_MODE_MAX_SCHEMA or v < CONTEXT_MODE_MIN_SCHEMA:
                return {"ok": False, "upstream_schema_version": v,
                        "reason": f"SCHEMA_UNSUPPORTED: user_version {v} not in "
                                  f"[{CONTEXT_MODE_MIN_SCHEMA},{CONTEXT_MODE_MAX_SCHEMA}]"}
            have = {r[0] for r in self._db.execute("SELECT name FROM pragma_table_info('events')")}
            if not have:
                return {"ok": False, "reason": "SCHEMA_UNSUPPORTED: events table missing", "upstream_schema_version": v}
            missing = [c for c in _REQUIRED_COLS if c not in have]
            if missing:
                return {"ok": False, "reason": f"SCHEMA_UNSUPPORTED: events missing {','.join(missing)}",
                        "upstream_schema_version": v}
            self._cols = _REQUIRED_COLS + [c for c in _OPTIONAL_COLS if c in have]
            return {"ok": True, "upstream_schema_version": v}
        except Exception as e:  # noqa: BLE001 - probe never raises
            self.close()
            return {"ok": False, "reason": f"PROBE_ERROR: {e}"}

    def streams(self) -> list["ContextModeAdapter"]:
        return [self]

    def close(self) -> None:
        if self._db is not None:
            try:
                self._db.close()
            except Exception:  # noqa: BLE001
                pass
        self._db = None

    def _high_water(self) -> int:
        db = self._conn()
        hw = 0
        try:
            r = db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
            if r is not None:
                hw = to_number(r[0])
        except sqlite3.Error:
            pass  # no AUTOINCREMENT table
        m = db.execute("SELECT max(seq) AS m FROM events").fetchone()[0]
        return max(hw, to_number(m if m is not None else 0))

    def check(self) -> StreamCheck:
        if not os.path.exists(self.locator):
            return StreamCheck(epoch="", high_water=0, exists=False, mtime_ms=None)
        mtime = _mtime_ms(self.locator)
        wal = self.locator + "-wal"
        if os.path.exists(wal):
            mtime = max(mtime, _mtime_ms(wal))
        return StreamCheck(epoch=file_identity(self.locator), high_water=self._high_water(), exists=True,
                           mtime_ms=math.floor(mtime))

    def changed(self, since: Cursor | None) -> bool:
        if since is None:
            return True
        c = self.check()
        return not c.exists or c.epoch != since.source_epoch or c.high_water != to_number(since.value)

    def count_through(self, cursor: Cursor) -> int:
        r = self._conn().execute("SELECT count(*) AS c FROM events WHERE seq <= ?", (to_number(cursor.value),)).fetchone()
        return int(r[0])

    def missing_refs(self, refs: list[str]) -> list[str]:
        db = self._conn()
        out: list[str] = []
        for ref in refs:
            m = _EVENTS_REF.match(ref)
            if m and db.execute("SELECT 1 AS x FROM events WHERE seq = ?", (int(m.group(1)),)).fetchone() is None:
                out.append(ref)
        return out

    def pull(self, since: Cursor | None, limit: int) -> StreamPullResult:
        db = self._conn()
        start = to_number(since.value) if since is not None else 0
        rows = db.execute(f"SELECT {', '.join(self._cols)} FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
                          (start, limit)).fetchall()
        records: list[RawRecord] = []
        for row in rows:
            r = dict(row)
            kind, role = _KIND_MAP.get(js_string(r["kind"]), ("other", None))
            meta: dict[str, Any] = {"upstream_kind": r["kind"]}
            for c in _META_COLS:
                if r.get(c) is not None:
                    meta[c] = r[c]
            body = r["body"]
            if body is None:
                body = ""
            elif isinstance(body, bytes):
                body = body.decode("utf-8", errors="replace")
            else:
                body = str(body)
            if kind == "prompt":
                kind, role, meta = apply_origin(body, kind, role, meta, sidechain=bool(r.get("subagent")))
            records.append(RawRecord(
                source_ref=f"events:{r['seq']}",
                stream_key="",
                source_seq=to_number(r["seq"]),
                kind=kind,  # type: ignore[arg-type]
                role=role,  # type: ignore[arg-type]
                tool=r.get("tool"),
                path=r.get("path"),
                turn=None if r.get("turn") is None else to_number(r["turn"]),
                parent_ref=r.get("call_id"),
                occurred_at=to_number(r["created_at"]),
                session_key=js_string(r["session_id"]),
                project_hint=r.get("worktree"),
                body=body,
                meta=meta,
            ))
        last = records[-1].source_seq if records else start
        epoch = file_identity(self.locator) if os.path.exists(self.locator) else ""
        return StreamPullResult(records=records, next=Cursor(value=str(last), source_epoch=epoch),
                                exhausted=len(rows) < limit)
