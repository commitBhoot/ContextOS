"""Seed data for retrieval tests: two projects, shared words, graph edges, summaries."""
from __future__ import annotations

import calendar
import hashlib
from dataclasses import dataclass

from contextos.core import open_db

NOW = calendar.timegm((2026, 12, 15, 12, 0, 0)) * 1000
DAY = 86_400_000


def h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


@dataclass
class Seeded:
    db: object
    A: int
    B: int
    sA: int
    sB: int
    ids: dict


def seed() -> Seeded:
    db = open_db(":memory:")
    ids: dict[str, int] = {}

    def ex(sql: str, *p) -> int:
        return db.execute(sql, list(p)).lastrowid

    def project(key, name, root):
        return ex("INSERT INTO project(project_key,name,root_path,created_at) VALUES (?,?,?,?)", key, name, root, NOW - 90 * DAY)

    A = project("aaaaaaaaaaaaaaaa", "alpha", "C:/work/alpha")
    B = project("bbbbbbbbbbbbbbbb", "beta", "C:/work/beta")

    def mk(pid, ext, last, reuse=None):
        src = reuse if reuse is not None else ex(
            "INSERT INTO source(project_id,adapter,locator,adapter_version,created_at) VALUES (?, 'context-mode', ?, '1', ?)",
            pid, f"loc-{pid}", NOW)
        sess = ex("INSERT INTO session(project_id,source_id,external_session_id,agent,started_at,last_activity_at,record_count) VALUES (?,?,?,?,?,?,?)",
                  pid, src, ext, "claude-code", last - DAY, last, 3)
        if reuse is None:
            ex("INSERT INTO ingest_run(source_id,started_at,finished_at,status) VALUES (?,?,?,'ok')", src, NOW - 1000, NOW)
        return {"src": src, "sess": sess}

    a = mk(A, "8f2a0000aaaa", NOW - 2 * DAY)
    a2 = mk(A, "31bc0000bbbb", NOW - 1 * DAY, a["src"])
    b = mk(B, "77770000cccc", NOW - 1 * DAY)
    seq = 0

    def rec(pid, s, kind, body, age_days, path, cat=None):
        nonlocal seq
        seq += 1
        rid = ex("""INSERT INTO source_record(project_id,source_id,session_id,source_ref,source_seq,kind,path,occurred_at,ingested_at,content_hash,body_redacted,redacted_hash,byte_len,redaction_ruleset)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'r1')""", pid, s["src"], s["sess"], f"events:{seq}", seq, kind, path,
                 int(NOW - age_days * DAY), NOW, h(f"c{seq}{body}"), body, h(body), len(body))
        if cat:
            ex("INSERT INTO classification(record_id,project_id,category,confidence,classifier,classifier_version,rule_id,tier,created_at) VALUES (?,?,?,0.9,'rules','1','r1','extracted',?)",
               rid, pid, cat, NOW)
        return rid

    def item(pid, s, kind, status, title, body, age_days, rec_id, tier="extracted", conf=0.9):
        t = int(NOW - age_days * DAY)
        if tier == "extracted":
            return ex("""INSERT INTO item(project_id,kind,tier,status,title,body,dedupe_key,confidence,primary_record_id,session_id,rule_id,generator_version,first_seen_at,last_seen_at,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,'rule1','1',?,?,?,?)""", pid, kind, tier, status, title, body, h(kind + title + body), conf, rec_id, s["sess"], t, t, t, t)
        return ex("""INSERT INTO item(project_id,kind,tier,status,title,body,dedupe_key,confidence,session_id,generator,generator_version,first_seen_at,last_seen_at,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,'local_model:x','1',?,?,?,?)""", pid, kind, tier, status, title, body, h(kind + title + body), conf, s["sess"], t, t, t, t)

    # ---- project A ----
    r1 = rec(A, a, "decision", "we decided sqlite with fts5, no database server", 5, None, "decisions")
    r2 = rec(A, a, "edit", "edit cm-adapter add user_version check", 3, "src/ingest/cm-adapter.ts", "development")
    r3 = rec(A, a, "toolerr", "SCHEMA_STALE error on user_version 12", 1, "src/ingest/cm-adapter.ts", "debugging")
    r4 = rec(A, a2, "decision", "raw never modified keep copy on source purge", 6, None, "architecture")
    r5 = rec(A, a2, "cmd", "npm test passed coverage ok", 2, None, "testing")
    ids["dec1"] = item(A, a, "decision", "open", "Use SQLite with FTS5", "No database server; single file store with FTS5 indexes.", 5, r1)
    ids["decNear"] = item(A, a, "decision", "open", "Use SQLite with FTS5.", "No database server; single file store with FTS5 indexes!", 5, r1, "extracted", 0.8)
    ids["dec2"] = item(A, a2, "decision", "open", "Raw records are never modified", "Keep a copy when the source purges.", 6, r4)
    ids["decOld"] = item(A, a, "decision", "superseded", "Use Postgres for storage", "Old plan with a database server.", 40, r1)
    ids["decNew"] = ids["dec1"]
    ids["con1"] = item(A, a, "constraint", "open", "No network access in foreground path", "Foreground reads only the index.", 20, r1)
    ids["iss1"] = item(A, a, "issue", "open", "SCHEMA_STALE on user_version 12", "adapter refuses newer upstream schema", 1, r3)
    ids["iss2"] = item(A, a, "issue", "resolved", "Adapter crash on empty events table", "fixed by guard", 10, r2)
    ids["imp1"] = item(A, a, "implementation", "resolved", "edit: add user_version check", "cm-adapter checks PRAGMA user_version before pull", 3, r2)
    ids["imp2"] = item(A, a2, "implementation", "open", "test runner configured", "node --test over packages", 2, r5)
    ids["fact1"] = item(A, a, "fact", "open", "Node 26 runs typescript natively", "", 4, r1)
    ids["dep1"] = item(A, a, "dependency", "open", "node:sqlite", "built-in sqlite driver", 8, r2)
    ids["genDec"] = item(A, a, "decision", "open", "Generated: storage direction", "model thinks sqlite is right", 3, 0, "generated", 0.6)
    rel = "INSERT INTO relation(project_id,src_type,src_id,dst_type,dst_id,type,tier,rule_id,created_at) VALUES (?,'item',?,'item',?,?,'extracted','rl',?)"
    ex(rel, A, ids["dec1"], ids["decOld"], "supersedes", NOW)
    ex(rel, A, ids["iss1"], ids["imp1"], "depends_on", NOW)
    ex(rel, A, ids["dec2"], ids["con1"], "conflicts_with", NOW)
    ex("INSERT INTO item_evidence(item_id,record_id,role) VALUES (?,?,'primary')", ids["imp1"], r2)
    ex("INSERT INTO item_evidence(item_id,record_id,role) VALUES (?,?,'primary')", ids["iss1"], r3)
    sm = "INSERT INTO summary(project_id,scope,scope_ref,body,version,generator,generator_version,input_hash,{c}created_at) VALUES (?,?,?,?,1,?,'1',?,{v}?)"
    ids["sumProj"] = ex(sm.format(c="input_max_record_id,", v="?,"), A, "project", "",
                        "Project alpha is a ContextOS ingest and retrieval service built on SQLite FTS5. Foreground path never scans raw history.",
                        "template:p", "x", r5, NOW - DAY)
    ids["sumSess"] = ex(sm.format(c="", v=""), A, "session", "8f2a0000aaaa",
                        "Session about adapter schema versions and user_version handling.", "template:s", "y", NOW - DAY)
    # summary covered by already-included items
    ids["sumCovered"] = ex(sm.format(c="", v=""), A, "category", "decisions",
                           "Storage decision recap: sqlite with fts5 and no database server; raw never modified.", "template:c", "z", NOW - DAY)
    si = "INSERT INTO summary_input(summary_id,input_type,input_id) VALUES (?,'item',?)"
    ex(si, ids["sumCovered"], ids["dec1"])
    ex(si, ids["sumCovered"], ids["dec2"])
    ex(si, ids["sumSess"], ids["iss1"])

    # ---- project B: shares the word sqlite / secrets ----
    rb1 = rec(B, b, "decision", "beta decision about sqlite and a SECRETWORD_BETA token", 1, "src/beta.ts", "decisions")
    ids["bDec"] = item(B, b, "decision", "open", "Beta uses SQLite SECRETWORD_BETA", "beta-only decision text about sqlite", 1, rb1)
    ids["bIss"] = item(B, b, "issue", "open", "Beta issue SECRETWORD_BETA", "beta only", 1, rb1)
    ex(sm.format(c="", v=""), B, "project", "", "Beta project SECRETWORD_BETA summary", "template:p", "b", NOW)
    return Seeded(db, A, B, a["sess"], b["sess"], ids)
