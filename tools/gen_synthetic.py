"""Seeded synthetic ContextOS corpus generator (deterministic for a given --seed).

Usage: python tools/gen_synthetic.py --events 10000 --db <out.db> --seed 1
Python port of Memora's tools/gen-synthetic.ts. Stdlib only; run with the repo venv.
"""
from __future__ import annotations

import argparse
import bisect
import calendar
import hashlib
import json
import math
import os
import time

from contextos.core.db import open_db

PROJECTS = 3
COMMIT_EVERY = 5000
MIX = [("cmd", 55), ("edit", 20), ("prompt", 10), ("toolerr", 8), ("other", 6), ("decision", 1)]
ROLE = {
    "prompt": ("user", None), "cmd": ("tool", "Bash"), "edit": ("tool", "Edit"),
    "toolerr": ("tool", "Bash"), "decision": ("assistant", None), "other": ("system", None),
}
BASE_MS = calendar.timegm((2025, 12, 15, 0, 0, 0)) * 1000  # Date.parse('2025-12-15T00:00:00Z')
SPAN_MS = 365 * 86_400_000
REDACT_PH = "[REDACTED:aws_access_key]"
RULESET = "synthetic-redact-v1"
# median 400 B, p99 40 KB => sigma = ln(100) / z99
LOG_SIGMA = math.log(100) / 2.326
M32 = 0xFFFFFFFF

WORDS = [
    "the", "a", "to", "of", "and", "is", "we", "should", "because", "so", "with", "from", "this", "that",
    "fix", "run", "check", "architecture", "module", "boundary", "interface", "adapter", "schema",
    "migration", "index", "query", "cache", "worker", "ingest", "redaction", "checkpoint", "session",
    "transcript", "summary", "decision", "rollback", "latency", "throughput", "timeout", "retry", "error",
    "stacktrace", "exception", "assertion", "failing", "flaky", "regression", "fixture", "snapshot",
    "coverage", "integration", "benchmark", "refactor", "design", "tradeoff", "constraint", "dependency",
    "sqlite", "wal", "vacuum", "pragma", "transaction", "commit", "merge", "branch", "review", "pending",
    "resolved", "reproduce", "hypothesis", "bisect", "trace", "profile", "mock", "contract", "invariant",
    "budget", "ranking", "relevance", "recall", "precision", "build", "failed", "passed", "debug", "test",
    "null", "undefined",
]
IDENTS = [
    "openDb", "ingestWorker", "parseEvent", "compileContext", "searchProject", "retrieveSession",
    "classifyRecord", "redactBody", "contentHash", "checkpointCursor", "summaryBuilder", "itemExtractor",
    "runMigration", "bm25Rank", "projectKey", "sourceAdapter",
]
PATHS = [
    "packages/core/schema.sql", "packages/core/src/db.ts", "packages/core/src/ingest.ts",
    "packages/core/src/search.ts", "packages/adapters/context-mode/index.ts",
    "packages/adapters/transcript/index.ts", "docs/design/02-schema-notes.md",
    "docs/design/04-testing-eval.md", "tests/fixtures/events.json", "tools/bench-search.ts",
]
VOCAB = WORDS + IDENTS + PATHS


class Mulberry32:
    """Seeded PRNG, bit-for-bit the same as the TS mulberry32 (u32 arithmetic masked)."""

    def __init__(self, seed: int) -> None:
        self.a = seed & M32

    def __call__(self) -> float:
        self.a = (self.a + 0x6D2B79F5) & M32
        t = self.a
        t = ((t ^ (t >> 15)) * (t | 1)) & M32
        t ^= (t + (((t ^ (t >> 7)) * (t | 61)) & M32)) & M32
        return ((t ^ (t >> 14)) & M32) / 4294967296


CUM: list[float] = []
_acc = 0.0
for _i in range(len(VOCAB)):
    _acc += 1 / ((_i + 1) ** 1.07)
    CUM.append(_acc)
CUM_TOTAL = _acc


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def prefix_for(kind: str, path: str | None) -> str:
    if kind == "prompt":
        return "User: "
    if kind == "cmd":
        return "$ "
    if kind == "edit":
        return f"Edited {path}: "
    if kind == "toolerr":
        return "Error: "
    if kind == "decision":
        return "Decision: "
    return ""


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate a seeded synthetic ContextOS DB.")
    ap.add_argument("--events", type=int, default=10000)
    ap.add_argument("--db", required=True)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    if args.events < 1:
        ap.error("--events must be a positive integer")
    TOTAL, DB_PATH, SEED = args.events, args.db, args.seed

    rnd = Mulberry32(SEED)

    def pick(xs):
        return xs[int(rnd() * len(xs))]

    def gauss() -> float:
        u = max(rnd(), 1e-12)
        return math.sqrt(-2 * math.log(u)) * math.cos(2 * math.pi * rnd())

    def zipf_word() -> str:
        x = rnd() * CUM_TOTAL
        return VOCAB[min(bisect.bisect_left(CUM, x), len(VOCAB) - 1)]

    def pick_kind() -> str:
        x = rnd() * 100
        for k, w in MIX:
            x -= w
            if x < 0:
                return k
        return "other"

    def build_body(prefix: str, target_len: int, secret, needle):
        """Build original and redacted text in lockstep so redaction offsets index body_redacted."""
        orig = [prefix]
        red = [prefix]
        olen = rlen = len(prefix)
        redactions: list[dict] = []
        secret_at = math.floor(target_len * (0.1 + 0.6 * rnd())) if secret else -1
        placed = secret is None
        while olen < target_len or not placed:
            if not placed and olen >= secret_at:
                start = rlen
                orig.append(secret)
                olen += len(secret)
                red.append(REDACT_PH)
                rlen += len(REDACT_PH)
                redactions.append({"rule_id": "aws-access-key", "start": start,
                                   "end": start + len(REDACT_PH), "kind": "aws_access_key"})
                placed = True
            else:
                w = zipf_word()
                orig.append(w)
                olen += len(w)
                red.append(w)
                rlen += len(w)
            orig.append(" ")
            red.append(" ")
            olen += 1
            rlen += 1
        if needle:
            orig.append(needle)
            red.append(needle)
        return "".join(orig).rstrip(), "".join(red).rstrip(), redactions

    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(DB_PATH + suffix):
            os.remove(DB_PATH + suffix)
    t0 = time.perf_counter()
    db = open_db(DB_PATH)

    class Src:
        __slots__ = ("id", "proj_idx", "project_id", "adapter", "run_id", "sessions", "rec_count")

    # ingest_run rows are created first (source_record FKs need a run id).
    sources: list[Src] = []
    db.execute("BEGIN")
    for p in range(PROJECTS):
        key = sha256(f"synthetic-{SEED}-project-{p}")[:16]
        cur = db.execute("INSERT INTO project(project_key, name, root_path, created_at) VALUES (?,?,?,?)",
                         (key, f"synthetic-project-{p + 1}", None, BASE_MS))
        project_id = cur.lastrowid
        db.execute("INSERT INTO project_acl(project_id, principal, role, granted_at) VALUES (?,?,?,?)",
                   (project_id, "os:synthetic", "owner", BASE_MS))
        for adapter in ("context-mode", "claude-transcript"):
            locator = (f"synthetic://project-{p + 1}/context.db" if adapter == "context-mode"
                       else f"synthetic://project-{p + 1}/claude-projects")
            cur = db.execute(
                "INSERT INTO source(project_id, adapter, locator, adapter_version, upstream_schema_version, "
                "enabled, created_at) VALUES (?,?,?,?,?,1,?)",
                (project_id, adapter, locator, "0.1.0-synthetic",
                 11 if adapter == "context-mode" else None, BASE_MS))
            source_id = cur.lastrowid
            cur = db.execute("INSERT INTO ingest_run(source_id, started_at, finished_at, status) "
                             "VALUES (?,?,?,'ok')", (source_id, BASE_MS, BASE_MS + SPAN_MS))
            s = Src()
            s.id, s.proj_idx, s.project_id, s.adapter = source_id, p, project_id, adapter
            s.run_id, s.sessions, s.rec_count = cur.lastrowid, [], 0
            sources.append(s)
    db.execute("COMMIT")

    seq = produced = session_no = needles = canaries = near_dups = 0
    body_bytes = 0
    pending = 0
    record_sql = (
        "INSERT INTO source_record(project_id, source_id, session_id, ingest_run_id, source_ref, source_seq, "
        "stream_key, version, kind, role, tool, path, turn, parent_ref, occurred_at, ingested_at, content_hash, "
        "body_redacted, redacted_hash, byte_len, redaction_count, redactions, redaction_ruleset, upstream_meta) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    db.execute("BEGIN")
    while produced < TOTAL:
        length = min(20 + int(rnd() * 481), TOTAL - produced)  # sessions of 20-500 events
        src = pick(sources)
        p = src.proj_idx
        session_no += 1
        ext_id = f"syn-{SEED}-{session_no}"
        started = BASE_MS + int(rnd() * SPAN_MS)
        is_transcript = src.adapter == "claude-transcript"
        parent = pick(src.sessions) if (is_transcript and src.sessions and rnd() < 0.1) else None
        stream = f"projects/{ext_id}.jsonl" if is_transcript else ""

        times: list[int] = []
        tt = started
        for _ in range(length):
            tt += math.floor(-math.log(1 - rnd()) * 60_000) + 1000
            times.append(tt)
        branch = "feat/" + pick(["contextos", "ingest", "search", "compile"])
        cur = db.execute(
            "INSERT INTO session(project_id, source_id, external_session_id, parent_session_id, agent, worktree, "
            "git_branch, cwd, started_at, last_activity_at, record_count) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (src.project_id, src.id, ext_id, parent, "claude-code" if is_transcript else "context-mode",
             f"wt-{p + 1}", branch, f"C:/synthetic/project-{p + 1}", started, times[length - 1], length),
        )
        sess_id = cur.lastrowid
        src.sessions.append(sess_id)

        prev_ref = None
        prev = None
        for i in range(length):
            seq += 1
            kind = pick_kind()
            role, tool = ROLE[kind]
            path = pick(PATHS) if kind == "edit" else (pick(PATHS) if rnd() < 0.1 else None)
            ref = f"{stream}#{seq}" if is_transcript else f"events:{seq}"
            if prev is not None and rnd() < 0.01:
                # near-duplicate: previous body with a small suffix (new content_hash, same redaction offsets)
                body = (f"{prev[0]} retry", f"{prev[1]} retry", prev[2])
                near_dups += 1
            else:
                target = min(200_000, max(16, round(400 * math.exp(LOG_SIGMA * gauss()))))
                secret = f"AKIACANARY{seq:010d}" if rnd() < 0.05 else None
                needle = f"ctxneedle{seq}x{SEED}" if rnd() < 0.02 else None
                if secret:
                    canaries += 1
                if needle:
                    needles += 1
                body = build_body(prefix_for(kind, path), target, secret, needle)
            orig, red, redactions = body
            red_json = json.dumps(redactions, separators=(",", ":")) if redactions else None
            byte_len = len(orig.encode("utf-8"))
            body_bytes += byte_len
            occurred = times[i]
            db.execute(record_sql, (
                src.project_id, src.id, sess_id, src.run_id, ref, (i + 1) if is_transcript else seq, stream,
                1, kind, role, tool, path, i // 3, prev_ref,
                occurred, occurred + 1000 + int(rnd() * 60_000),
                sha256(orig), red, sha256(red),
                byte_len, len(redactions), red_json, RULESET, None,
            ))
            prev_ref = ref if is_transcript else None
            prev = body
            src.rec_count += 1
            produced += 1
            pending += 1
        if pending >= COMMIT_EVERY:
            db.execute("COMMIT")
            db.execute("BEGIN")
            pending = 0
    db.execute("COMMIT")

    db.execute("BEGIN")
    for s in sources:
        db.execute("UPDATE ingest_run SET records_seen = ?, records_inserted = ? WHERE id = ?",
                   (s.rec_count, s.rec_count, s.run_id))
    db.execute("COMMIT")

    t_fts = time.perf_counter()
    db.execute("INSERT INTO record_fts(record_fts) VALUES('optimize')")
    fts_ms = (time.perf_counter() - t_fts) * 1000
    db.close()
    gen_ms = (time.perf_counter() - t0) * 1000

    print(json.dumps({
        "db": DB_PATH, "seed": SEED, "events": produced, "projects": PROJECTS, "sources": len(sources),
        "sessions": session_no, "needles": needles, "canaries": canaries, "nearDups": near_dups,
        "meanBodyBytes": round(body_bytes / produced), "genMs": round(gen_ms), "ftsOptimizeMs": round(fts_ms),
    }, indent=2))


if __name__ == "__main__":
    main()
