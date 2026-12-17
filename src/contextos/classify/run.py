"""Incremental, idempotent classification pass.

Only records lacking a classification row for the current classifier_version are processed; every
processed record gets >= 1 row (general fallback).
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from .extract import ExtractStats, RecordRow, extract_and_store
from .rules import CLASSIFIER_VERSION, classify_record
from .summarize import summarize_session
from .supersede import detect_supersession


@dataclass
class RunStats:
    records: int = 0
    classifications: int = 0
    items_new: int = 0
    items_seen: int = 0
    resolved: int = 0
    summaries: int = 0
    supersedes: int = 0
    conflicts: int = 0


_PENDING = """SELECT r.id, r.project_id, r.session_id, r.kind, r.role, r.tool, r.path, r.source_seq, r.occurred_at,
            r.body_redacted, r.redacted_hash, r.upstream_meta
       FROM source_record r
      WHERE (? IS NULL OR r.project_id = ?)
        AND NOT EXISTS (SELECT 1 FROM classification c WHERE c.record_id = r.id AND c.classifier = 'rules'
                          AND c.classifier_version = ?)
      ORDER BY r.project_id, r.session_id, r.occurred_at, COALESCE(r.source_seq, 0), r.id
      LIMIT ?"""
_INSERT = """INSERT OR IGNORE INTO classification(record_id,project_id,category,confidence,classifier,classifier_version,rule_id,tier,created_at)
     VALUES (?,?,?,?,'rules',?,?,'extracted',?)"""


def classify_pending(db: sqlite3.Connection, *, now: int | None = None, batch_size: int = 500,
                     project_id: int | None = None, summarize: bool = True) -> RunStats:
    now = int(time.time() * 1000) if now is None else now
    stats = RunStats()
    ex = ExtractStats()
    sessions: dict[int, None] = {}
    projects: dict[int, None] = {}

    while True:
        rows = [RecordRow(**dict(r)) for r in db.execute(_PENDING, (project_id, project_id, CLASSIFIER_VERSION, batch_size))]
        if not rows:
            break
        own_tx = not db.in_transaction
        if own_tx:
            db.execute("BEGIN IMMEDIATE")
        try:
            for rec in rows:
                for c in classify_record(rec):
                    r = db.execute(_INSERT, (rec.id, rec.project_id, c.category, c.confidence, CLASSIFIER_VERSION,
                                             c.rule_id, now))
                    stats.classifications += r.rowcount
                extract_and_store(db, rec, now, ex)
                stats.records += 1
                if rec.session_id is not None:
                    sessions[rec.session_id] = None
                projects[rec.project_id] = None
            if own_tx:
                db.execute("COMMIT")
        except BaseException:
            if own_tx:
                db.execute("ROLLBACK")
            raise

    if projects or sessions:
        own_tx = not db.in_transaction
        if own_tx:
            db.execute("BEGIN IMMEDIATE")
        try:
            for p in projects:
                s = detect_supersession(db, p, now)
                stats.supersedes += s.supersedes
                stats.conflicts += s.conflicts
            if summarize:
                for s_id in sessions:
                    if summarize_session(db, s_id, now) is not None:
                        stats.summaries += 1
            if own_tx:
                db.execute("COMMIT")
        except BaseException:
            if own_tx:
                db.execute("ROLLBACK")
            raise
    stats.items_new, stats.items_seen, stats.resolved = ex.items_new, ex.items_seen, ex.resolved
    return stats
