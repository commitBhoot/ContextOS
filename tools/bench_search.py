"""Read-only FTS5 search latency benchmark over a ContextOS DB (synthetic or real).

Usage: python tools/bench_search.py --db <file.db> [--reps 100]
Python port of Memora's tools/bench-search.ts. Stdlib only; run with the repo venv.
"""
from __future__ import annotations

import argparse
import math
import os
import time

from contextos.core.db import open_readonly

QUERIES = [
    "architecture", "migration", "debug", "timeout", "regression", "fixture", "schema", "checkpoint",
    "redaction", "summary", "worker OR ingest", "sqlite AND wal", '"transaction commit"', "flaky test",
    "tradeoff constraint", "benchmark latency", "decision rollback", "interface adapter", "cache timeout",
    "ctxneedle*",
]
SEARCH_SQL = (
    "SELECT r.id FROM record_fts "
    "JOIN source_record AS r ON r.id = record_fts.rowid "
    "WHERE record_fts MATCH ? AND r.project_id = ? "
    "ORDER BY bm25(record_fts) LIMIT 20"
)


def percentile(sorted_vals: list[float], p: float) -> float:
    idx = max(0, math.ceil((p / 100) * len(sorted_vals)) - 1)
    return sorted_vals[idx]


def main() -> None:
    ap = argparse.ArgumentParser(description="FTS5 search latency benchmark (read-only).")
    ap.add_argument("--db", required=True)
    ap.add_argument("--reps", type=int, default=100)
    args = ap.parse_args()
    if args.reps < 1:
        ap.error("--reps must be a positive integer")
    db_path, reps = args.db, args.reps

    db = open_readonly(db_path)
    project_ids = [r[0] for r in db.execute("SELECT id FROM project ORDER BY id").fetchall()]
    records = db.execute("SELECT count(*) FROM source_record").fetchone()[0]

    everything: list[float] = []
    rows: list[str] = []
    for i, q in enumerate(QUERIES):
        pid = project_ids[i % len(project_ids)]
        db.execute(SEARCH_SQL, (q, pid)).fetchall()  # warm-up, not timed
        samples: list[float] = []
        hits = 0
        for _ in range(reps):
            t = time.perf_counter()
            res = db.execute(SEARCH_SQL, (q, pid)).fetchall()
            samples.append((time.perf_counter() - t) * 1000)
            hits = len(res)
        everything.extend(samples)
        s = sorted(samples)
        rows.append(f"| `{q}` | {pid} | {hits} | {percentile(s, 50):.3f} | "
                    f"{percentile(s, 95):.3f} | {percentile(s, 99):.3f} |")
    all_sorted = sorted(everything)
    db.close()

    size = os.path.getsize(db_path)
    if os.path.exists(db_path + "-wal"):
        size += os.path.getsize(db_path + "-wal")
    print(f"DB: {db_path}")
    print(f"records: {records}, projects: {len(project_ids)}, reps per query: {reps}\n")
    print("| query | project_id | hits (top 20 cap) | p50 ms | p95 ms | p99 ms |")
    print("|---|---|---|---|---|---|")
    print("\n".join(rows))
    print(f"| **ALL ({len(all_sorted)} samples)** | - | - | {percentile(all_sorted, 50):.3f} | "
          f"{percentile(all_sorted, 95):.3f} | {percentile(all_sorted, 99):.3f} |")
    print(f"\nDB size: {size / 1048576:.1f} MiB ({size} bytes, main file + WAL if present)")


if __name__ == "__main__":
    main()
