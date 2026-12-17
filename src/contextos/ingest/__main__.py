"""`python -m contextos.ingest --db <store.db> --project <name> --transcript <file.jsonl>`.

Loads one Claude Code transcript file into a ContextOS store (created if missing): ingest with redaction,
then classify, extract and summarize. Prints counts only, never transcript text.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from typing import Sequence

from contextos.classify import classify_pending
from contextos.core import SchemaStaleError, open_db

from .ingest import ingest_source
from .transcript_adapter import TranscriptAdapter, TranscriptFileAdapter


class _SingleTranscript(TranscriptAdapter):
    """The transcript adapter narrowed to one file instead of a whole project directory."""

    def probe(self) -> dict:
        return {"ok": True} if os.path.isfile(self.locator) else {"ok": False, "reason": "NOT_FOUND"}

    def streams(self) -> list[TranscriptFileAdapter]:
        return [TranscriptFileAdapter(self.locator, os.path.basename(self.locator))]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m contextos.ingest",
                                     description="Load a Claude Code transcript into a ContextOS store.")
    parser.add_argument("--db", required=True, help="ContextOS SQLite store (created if missing)")
    parser.add_argument("--project", required=True, help="project name to file the records under")
    parser.add_argument("--transcript", required=True, help="Claude Code transcript (.jsonl)")
    ns = parser.parse_args(argv)
    project = ns.project.strip()
    if not project:
        parser.error("--project must not be empty")
    # Checked before the store is opened, so a mistyped path does not leave an empty database behind.
    if not os.path.isfile(ns.transcript):
        parser.error(f"transcript not found: {ns.transcript}")

    try:
        db = open_db(ns.db)
        try:
            report = ingest_source(db, _SingleTranscript(os.path.abspath(ns.transcript)),
                                   project_key=project, project_name=project)
            if report.status != "ok":
                print(f"ingest {report.status}: {report.error}", file=sys.stderr)
                return 1
            stats = classify_pending(db, project_id=report.project_id)
            redactions = db.execute("SELECT coalesce(sum(redaction_count), 0) FROM source_record WHERE ingest_run_id = ?",
                                    (report.run_id,)).fetchone()[0]
            stored = db.execute("SELECT count(*) FROM source_record WHERE source_id = ?", (report.source_id,)).fetchone()[0]
        finally:
            db.close()
    except (OSError, sqlite3.Error, SchemaStaleError) as e:
        print(f"contextos-ingest: {e}", file=sys.stderr)
        return 1

    print(f"records:     {report.inserted} new, {report.dup} already stored")
    print(f"redactions:  {redactions}")
    print(f"classified:  {stats.records} records")
    print(f"items:       {stats.items_new} new")
    print(f"summaries:   {stats.summaries} written")
    if "parse_error" in report.anomalies:
        print(f"skipped:     {report.anomalies.count('parse_error')} unreadable lines")
    if not stored:
        print("note: the file holds no user or assistant records", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
