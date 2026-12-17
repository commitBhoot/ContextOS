"""Ingest runner: pulls from a source's streams, redacts, hashes, dedupes and appends raw records.

Invariants:
 - source_record is only INSERTed (DB triggers forbid UPDATE/DELETE).
 - Each batch's inserts and its checkpoint advance commit in ONE transaction (crash = replay, no loss/dup).
 - Idempotent: UNIQUE(source_id, source_ref, content_hash); a changed hash for a known ref is version+1.
 - Upstream purge / recreation / regression => source_anomaly + source_tombstone; our copies are kept.

The connection must be in autocommit mode (``isolation_level=None``, as ``open_db`` returns it):
transactions are issued explicitly with BEGIN IMMEDIATE / COMMIT / ROLLBACK.
"""
from __future__ import annotations

import hashlib
import math
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from contextos.core import Cursor, RawRecord

from ._jsutil import json_stringify, to_number, utf8, well_formed
from .redact import RULESET_ID, redact, redact_deep
from .contracts import IngestSource, StreamAdapter

__all__ = ["FaultPoint", "IngestReport", "ingest_source"]

AnomalyKind = Literal["purge", "cursor_regression", "row_count_drop", "file_recreated",
                      "schema_version_unknown", "hash_changed", "parse_error"]


@dataclass(frozen=True)
class FaultPoint:
    stage: Literal["after_insert", "before_checkpoint"]
    stream_key: str
    batch: int
    index: int


@dataclass
class IngestReport:
    run_id: int = 0
    source_id: int = 0
    project_id: int = 0
    status: Literal["ok", "refused", "failed"] = "ok"
    seen: int = 0
    inserted: int = 0
    dup: int = 0
    changed: int = 0
    tombstoned: int = 0
    anomalies: list[str] = field(default_factory=list)
    error: str | None = None


def _sha256(s: str) -> str:
    return hashlib.sha256(utf8(s)).hexdigest()


def _bind(params: tuple[Any, ...]) -> tuple[Any, ...]:
    # SQLite cannot store lone surrogates; JS/node:sqlite would write U+FFFD for them.
    return tuple(well_formed(p) if isinstance(p, str) else p for p in params)


@contextmanager
def _tx(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # already rolled back
        raise


_SQL = {
    "session_ins": """INSERT INTO session(project_id, source_id, external_session_id, agent, worktree, git_branch, cwd,
        started_at, last_activity_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source_id, external_session_id) DO NOTHING""",
    "session_sel": "SELECT id FROM session WHERE source_id = ? AND external_session_id = ?",
    "session_bump": """UPDATE session SET record_count = record_count + 1,
        last_activity_at = max(coalesce(last_activity_at, ?), ?), started_at = min(coalesce(started_at, ?), ?),
        agent = coalesce(agent, ?), worktree = coalesce(worktree, ?), git_branch = coalesce(git_branch, ?), cwd = coalesce(cwd, ?)
        WHERE id = ?""",
    "dup_sel": "SELECT 1 AS x FROM source_record WHERE source_id = ? AND source_ref = ? AND content_hash = ?",
    "max_ver": "SELECT max(version) AS v FROM source_record WHERE source_id = ? AND source_ref = ?",
    "rec_ins": """INSERT INTO source_record(project_id, source_id, session_id, ingest_run_id, source_ref, source_seq, stream_key,
        version, kind, role, tool, path, turn, parent_ref, occurred_at, ingested_at, content_hash, body_redacted, redacted_hash,
        byte_len, redaction_count, redactions, redaction_ruleset, upstream_meta)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id, source_ref, content_hash) DO NOTHING""",
    "anomaly_ins": """INSERT INTO source_anomaly(source_id, stream_key, kind, detected_at, old_cursor, new_cursor, details)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
    "tomb_ins": """INSERT INTO source_tombstone(source_id, source_ref, detected_at, anomaly_id, reason)
        VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_id, source_ref) DO NOTHING""",
    "live_refs": """SELECT DISTINCT r.source_ref AS ref FROM source_record r
        WHERE r.source_id = ? AND r.stream_key = ?
          AND NOT EXISTS (SELECT 1 FROM source_tombstone t WHERE t.source_id = r.source_id AND t.source_ref = r.source_ref)""",
    "cp_sel": """SELECT stream_key, cursor_kind, cursor_value, upstream_row_count, upstream_fingerprint, last_error
        FROM checkpoint WHERE source_id = ?""",
    "cp_upsert": """INSERT INTO checkpoint(source_id, stream_key, cursor_kind, cursor_value, upstream_max_seen, upstream_row_count,
          upstream_schema_version, upstream_fingerprint, file_mtime_ms, last_ok_at, last_error, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        ON CONFLICT(source_id, stream_key) DO UPDATE SET cursor_kind = excluded.cursor_kind, cursor_value = excluded.cursor_value,
          upstream_max_seen = excluded.upstream_max_seen, upstream_row_count = excluded.upstream_row_count,
          upstream_schema_version = excluded.upstream_schema_version, upstream_fingerprint = excluded.upstream_fingerprint,
          file_mtime_ms = excluded.file_mtime_ms, last_ok_at = excluded.last_ok_at, last_error = NULL, updated_at = excluded.updated_at""",
    "cp_err": "UPDATE checkpoint SET last_error = ?, updated_at = ? WHERE source_id = ? AND stream_key = ?",
}


class _Runner:
    def __init__(self, db: sqlite3.Connection, src: IngestSource, *, project_key: str, project_name: str | None,
                 root_path: str | None, batch_size: int, now: Callable[[], int] | None,
                 fault_hook: Callable[[FaultPoint], None] | None) -> None:
        self.db = db
        self.src = src
        self.project_key = project_key
        self.project_name = project_name
        self.root_path = root_path
        self.batch_size = max(1, batch_size)
        self.now: Callable[[], int] = now or (lambda: time.time_ns() // 1_000_000)
        self.fault_hook = fault_hook
        self.project_id = 0
        self.source_id = 0
        self.run_id = 0
        self.report = IngestReport()
        self.sessions: dict[str, int] = {}

    # -- sql helpers ---------------------------------------------------------------------------
    def _x(self, name_or_sql: str, *params: Any) -> sqlite3.Cursor:
        cur = self.db.execute(_SQL.get(name_or_sql, name_or_sql), _bind(params))
        cur.row_factory = sqlite3.Row  # name access regardless of the connection's row_factory
        return cur

    def _one(self, name_or_sql: str, *params: Any) -> sqlite3.Row | None:
        return self._x(name_or_sql, *params).fetchone()

    # -- bookkeeping ---------------------------------------------------------------------------
    def _bootstrap(self, schema_version: int | None) -> None:
        t = self.now()
        self._x("INSERT INTO project(project_key, name, root_path, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(project_key) DO NOTHING",
                self.project_key, self.project_name if self.project_name is not None else self.project_key,
                self.root_path, t)
        self.project_id = int(self._one("SELECT id FROM project WHERE project_key = ?", self.project_key)[0])
        self._x("""INSERT INTO source(project_id, adapter, locator, adapter_version, upstream_schema_version, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, adapter, locator) DO UPDATE SET adapter_version = excluded.adapter_version,
              upstream_schema_version = coalesce(excluded.upstream_schema_version, source.upstream_schema_version)""",
                self.project_id, self.src.adapter, self.src.locator, self.src.adapter_version, schema_version, t)
        self.source_id = int(self._one("SELECT id FROM source WHERE project_id = ? AND adapter = ? AND locator = ?",
                                       self.project_id, self.src.adapter, self.src.locator)[0])
        self.run_id = int(self._x("INSERT INTO ingest_run(source_id, started_at, status) VALUES (?, ?, 'running')",
                                  self.source_id, t).lastrowid)
        self.report = IngestReport(run_id=self.run_id, source_id=self.source_id, project_id=self.project_id)

    def _finish(self, status: Literal["ok", "refused", "failed"], error: str | None = None) -> None:
        r = self.report
        r.status = status
        if error:
            r.error = error
        self._x("""UPDATE ingest_run SET finished_at = ?, status = ?, records_seen = ?, records_inserted = ?, records_dup = ?,
            records_changed = ?, error = ? WHERE id = ?""",
                self.now(), status, r.seen, r.inserted, r.dup, r.changed, error, self.run_id)

    def _anomaly(self, stream_key: str, kind: AnomalyKind, old_c: int | None, new_c: int | None,
                 details: dict[str, Any]) -> int:
        self.report.anomalies.append(kind)
        cur = self._x("anomaly_ins", self.source_id, stream_key, kind, self.now(), old_c, new_c,
                      json_stringify(redact_deep(details).value))
        return int(cur.lastrowid)

    def _tombstone(self, refs: list[str], anomaly_id: int,
                   reason: Literal["purged", "file_deleted", "row_missing", "reset"]) -> None:
        t = self.now()
        for ref in refs:
            self.report.tombstoned += self._x("tomb_ins", self.source_id, ref, t, anomaly_id, reason).rowcount

    def _live_refs(self, stream_key: str) -> list[str]:
        return [r[0] for r in self._x("live_refs", self.source_id, stream_key).fetchall()]

    def _session_id(self, rec: RawRecord) -> int:
        key = rec.session_key or "(none)"
        sid = self.sessions.get(key)
        if sid is None:
            self._x("session_ins", self.project_id, self.source_id, key, None, None, None, None,
                    rec.occurred_at, rec.occurred_at)
            sid = int(self._one("session_sel", self.source_id, key)[0])
            self.sessions[key] = sid
        return sid

    # -- records -------------------------------------------------------------------------------
    def _insert_record(self, rec: RawRecord) -> None:
        self.report.seen += 1
        body = well_formed(rec.body)
        content_hash = _sha256(body)
        if self._one("dup_sel", self.source_id, rec.source_ref, content_hash) is not None:
            self.report.dup += 1
            return
        prev = self._one("max_ver", self.source_id, rec.source_ref)[0]
        version = 1 if prev is None else int(prev) + 1
        red = redact(body)
        meta_json: str | None = None
        if rec.meta:
            m = redact_deep(rec.meta)
            meta_obj = {**m.value, "_meta_redactions": m.count} if m.count else m.value
            meta_json = json_stringify(meta_obj)
        sid = self._session_id(rec)
        meta = rec.meta or {}

        def s(v: Any) -> str | None:
            return redact(v).body if isinstance(v, str) else None

        agent = s(meta.get("agent"))
        if agent is None and self.src.adapter == "claude-transcript":
            agent = "claude-code"
        t = self.now()
        self._x("rec_ins", self.project_id, self.source_id, sid, self.run_id, rec.source_ref, rec.source_seq,
                rec.stream_key, version, rec.kind, rec.role, rec.tool, rec.path, rec.turn, rec.parent_ref,
                rec.occurred_at, t, content_hash, red.body, _sha256(red.body), len(utf8(body)), red.count,
                json_stringify([x.to_dict() for x in red.redactions]) if red.count else None, RULESET_ID, meta_json)
        self._x("session_bump", rec.occurred_at, rec.occurred_at, rec.occurred_at, rec.occurred_at,
                agent, s(meta.get("worktree")), s(meta.get("gitBranch")), s(meta.get("cwd")), sid)
        self.report.inserted += 1
        if prev is not None:
            self.report.changed += 1
            self._anomaly(rec.stream_key, "hash_changed", None, rec.source_seq,
                          {"source_ref": rec.source_ref, "version": version})

    def _write_checkpoint(self, st: StreamAdapter, nxt: Cursor, max_seen: int, row_count: int | None,
                          mtime: float | None, schema_version: int | None) -> None:
        t = self.now()
        self._x("cp_upsert", self.source_id, st.stream_key, st.cursor_kind, to_number(nxt.value), max_seen, row_count,
                schema_version, nxt.source_epoch, None if mtime is None else math.floor(mtime), t, t)

    # -- streams -------------------------------------------------------------------------------
    def _handle_deleted_streams(self, current: set[str], cps: list[sqlite3.Row]) -> None:
        """Files that disappeared upstream: tombstone their refs once."""
        for cp in cps:
            if cp["stream_key"] in current or cp["last_error"] == "file_deleted":
                continue
            with _tx(self.db):
                refs = self._live_refs(cp["stream_key"])
                aid = self._anomaly(cp["stream_key"], "purge", cp["cursor_value"], None,
                                    {"reason": "file_deleted", "refs": len(refs)})
                self._tombstone(refs, aid, "file_deleted")
                self._x("cp_err", "file_deleted", self.now(), self.source_id, cp["stream_key"])

    def _process_stream(self, st: StreamAdapter, cp: sqlite3.Row | None, schema_version: int | None) -> None:
        chk = st.check()
        if not chk.exists:
            return
        cursor: Cursor | None = None
        if cp is not None:
            fp = cp["upstream_fingerprint"]
            cursor = Cursor(value=str(cp["cursor_value"]), source_epoch=fp if fp is not None else "")

        if cp is not None and cp["cursor_value"] > 0:
            reset: AnomalyKind | None = None
            if cp["upstream_fingerprint"] is not None and chk.epoch != cp["upstream_fingerprint"]:
                reset = "file_recreated"
            elif chk.high_water < cp["cursor_value"]:
                reset = "cursor_regression"
            if reset is not None:
                with _tx(self.db):
                    aid = self._anomaly(st.stream_key, reset, cp["cursor_value"], chk.high_water,
                                        {"old_epoch": cp["upstream_fingerprint"], "new_epoch": chk.epoch,
                                         "high_water": chk.high_water})
                    self._tombstone(st.missing_refs(self._live_refs(st.stream_key)), aid, "reset")
                    self._write_checkpoint(st, Cursor(value="0", source_epoch=chk.epoch), chk.high_water, 0,
                                           chk.mtime_ms, schema_version)
                cursor = None
            elif cp["upstream_row_count"] is not None:
                assert cursor is not None
                now_count = st.count_through(cursor)
                if now_count is not None and now_count < cp["upstream_row_count"]:
                    with _tx(self.db):
                        aid = self._anomaly(st.stream_key, "purge", cp["cursor_value"], cp["cursor_value"],
                                            {"reason": "row_count_drop", "rows_before": cp["upstream_row_count"],
                                             "rows_after": now_count})
                        self._tombstone(st.missing_refs(self._live_refs(st.stream_key)), aid, "purged")
                        self._write_checkpoint(st, cursor, chk.high_water, now_count, chk.mtime_ms, schema_version)

        if cursor is not None and not st.changed(cursor):
            return

        batch = 0
        while True:
            res = st.pull(cursor, self.batch_size)
            row_count = st.count_through(res.next)
            with _tx(self.db):
                for index, rec in enumerate(res.records):
                    self._insert_record(rec)
                    if self.fault_hook:
                        self.fault_hook(FaultPoint("after_insert", st.stream_key, batch, index))
                for a in getattr(res, "anomalies", None) or []:
                    self._anomaly(st.stream_key, a.kind, None, None, a.details)
                if self.fault_hook:
                    self.fault_hook(FaultPoint("before_checkpoint", st.stream_key, batch, len(res.records)))
                self._write_checkpoint(st, res.next, max(chk.high_water, to_number(res.next.value)), row_count,
                                       chk.mtime_ms, schema_version)
            advanced = (cursor is None or res.next.value != cursor.value
                        or res.next.source_epoch != cursor.source_epoch)
            cursor = res.next
            if res.exhausted or not advanced:
                break
            batch += 1

    def run(self) -> IngestReport:
        probe = self.src.probe()
        schema_version = probe.get("upstream_schema_version")
        if schema_version is None:
            schema_version = self.src.info().get("upstream_schema_version")
        self._bootstrap(schema_version)
        if not probe.get("ok"):
            reason = probe.get("reason") or "probe failed"
            if reason.startswith("SCHEMA_UNSUPPORTED"):
                open_ = self._one("""SELECT 1 AS x FROM source_anomaly WHERE source_id = ? AND kind = 'schema_version_unknown'
                    AND resolved_at IS NULL""", self.source_id)
                if open_ is None:
                    self._anomaly("", "schema_version_unknown", None, None,
                                  {"reason": reason, "upstream_schema_version": schema_version})
                self._finish("refused", reason)
            else:
                self._finish("failed", reason)
            return self.report
        try:
            streams = self.src.streams()
            cps = self._x("cp_sel", self.source_id).fetchall()
            by_key = {c["stream_key"]: c for c in cps}
            self._handle_deleted_streams({s.stream_key for s in streams}, cps)
            for st in streams:
                self._process_stream(st, by_key.get(st.stream_key), schema_version)
            self._finish("ok")
            return self.report
        except BaseException as e:
            self.sessions.clear()
            msg = redact(str(e) or type(e).__name__).body[:500]
            self._finish("failed", msg)
            raise


def ingest_source(db: sqlite3.Connection, src: IngestSource, *, project_key: str, project_name: str | None = None,
                  root_path: str | None = None, batch_size: int = 500, now: Callable[[], int] | None = None,
                  fault_hook: Callable[[FaultPoint], None] | None = None) -> IngestReport:
    """Run one ingest pass over one source.

    Raises (after recording a failed ingest_run) if a batch fails. ``fault_hook`` is test-only fault
    injection: raising from it simulates a crash mid-transaction.
    """
    return _Runner(db, src, project_key=project_key, project_name=project_name, root_path=root_path,
                   batch_size=batch_size, now=now, fault_hook=fault_hook).run()
