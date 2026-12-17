"""Freeze a snapshot of REAL sources (private, gitignored under data/private), rebuild a ContextOS DB from it,
and draw a stratified record sample for hand annotation. Re-runnable: the snapshot is only taken once.
usage: python tools/build_private_db.py <context_mode_db> <transcript_project_dir> [--seed 7]"""
import json, random, shutil, sqlite3, sys
from pathlib import Path
from contextos.core import open_db
from contextos.ingest import ContextModeAdapter, TranscriptAdapter, ingest_source
from contextos.classify import classify_pending

root = Path(__file__).resolve().parent.parent / "data" / "private"
snap = root / "snapshot"
cm_src, t_src = Path(sys.argv[1]), Path(sys.argv[2])
seed = int(sys.argv[sys.argv.index("--seed") + 1]) if "--seed" in sys.argv else 7
if not snap.exists():
    (snap / "transcripts").mkdir(parents=True)
    ro = sqlite3.connect(cm_src.resolve().as_uri() + "?mode=ro", uri=True)
    ro.backup(sqlite3.connect(snap / "context.db")); ro.close()
    shutil.copytree(t_src, snap / "transcripts", dirs_exist_ok=True)
dbp = root / "real.db"
for ext in ("", "-wal", "-shm"):
    Path(str(dbp) + ext).unlink(missing_ok=True)
db = open_db(dbp)
ingest_source(db, ContextModeAdapter(snap / "context.db"), project_key="real", project_name="real")
ingest_source(db, TranscriptAdapter(snap / "transcripts"), project_key="real", project_name="real")
classify_pending(db)

rng = random.Random(seed)
def rows(q): return [dict(r) for r in db.execute(q)]
with_items = rows("""select distinct r.id from source_record r join item i on i.primary_record_id=r.id
                     where r.kind in ('prompt','assistant')""")
no_items = rows("""select r.id from source_record r where r.kind in ('prompt','assistant') and length(r.body_redacted)>120
                   and not exists (select 1 from item i where i.primary_record_id=r.id)""")
other = rows("select r.id from source_record r where r.kind in ('edit','toolerr','cmd','tool_call','tool_result')")
pick = lambda xs, n: rng.sample(xs, min(n, len(xs)))
ids = [d["id"] for d in pick(with_items, 70) + pick(no_items, 40) + pick(other, 20)]
out = root / "gold_sample.jsonl"
with out.open("w", encoding="utf-8") as f:
    for i in ids:
        r = db.execute("select id,source_ref,stream_key,kind,role,tool,path,body_redacted from source_record where id=?", (i,)).fetchone()
        d = dict(r); d["body"] = d.pop("body_redacted")[:1500]; f.write(json.dumps(d, ensure_ascii=False) + "\n")
print("records", db.execute("select count(*) from source_record").fetchone()[0],
      "items", db.execute("select count(*) from item").fetchone()[0], "sample", len(ids), "->", out)
