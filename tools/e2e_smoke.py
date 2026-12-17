"""End-to-end smoke: real Context Mode DB + real transcript dir -> temp ContextOS DB -> classify -> compile.
usage: python tools/e2e_smoke.py <context_mode_db> <transcript_project_dir> "<query>"
Sources are opened read-only; output goes to a temp DB."""
import json, sys, tempfile, time
from pathlib import Path
from contextos.core import open_db
from contextos.ingest import ContextModeAdapter, TranscriptAdapter, ingest_source
from contextos.classify import classify_pending
from contextos.retrieval import create_service

cm_db, t_dir, query = sys.argv[1:4]
db = open_db(Path(tempfile.gettempdir()) / f"contextos-e2e-{int(time.time())}.db")
t0 = time.perf_counter()
r1 = ingest_source(db, ContextModeAdapter(cm_db), project_key="e2e", project_name="e2e")
r2 = ingest_source(db, TranscriptAdapter(t_dir), project_key="e2e", project_name="e2e")
t1 = time.perf_counter()
cls = classify_pending(db)
t2 = time.perf_counter()
print("ingest cm:", r1.seen, r1.inserted, r1.status, "| transcript:", r2.seen, r2.inserted, r2.status)
print("classify:", cls)
n = lambda q: db.execute(q).fetchone()[0]
print("rows:", dict(records=n("select count(*) from source_record"), items=n("select count(*) from item"),
      summaries=n("select count(*) from summary"), relations=n("select count(*) from relation")))
print("items by kind:", {r[0]: r[1] for r in db.execute("select kind,count(*) from item group by kind")})
svc = create_service(db)
t3 = time.perf_counter()
out = svc.compile_agent_context({"project": "e2e", "task": query, "token_budget": 4000})
t4 = time.perf_counter()
s = json.dumps(out)
print(f"timings ms: ingest {(t1-t0)*1e3:.0f}, classify {(t2-t1)*1e3:.0f}, compile {(t4-t3)*1e3:.1f}")
print("compiled bytes", len(s), "tok", out.get("tok"), "warn", out.get("warn"))
print(out.get("md", s)[:1800])
