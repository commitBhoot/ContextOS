#!/usr/bin/env python3
"""Evaluate extraction quality against hand-written gold annotations.

Rebuilds a fresh temp DB from the frozen snapshot in data/private/snapshot with the CURRENT code
(ingest both sources, then classify_pending), loads gold annotations, matches the items whose
primary record is each annotated record against the gold `expected` list, and prints a markdown
report. The same numbers are written as JSON (default data/private/eval_latest.json, gitignored).

Matching: a pair matches when kinds are equal (strict; kind-agnostic ignores kinds) AND
(token Jaccard >= 0.4 OR containment of the shorter token set in the longer >= 0.7). Matching is
greedy one-to-one, best-scoring pairs first. Actual text = title + ' ' + body[:300].

--split even|odd|all restricts scoring to gold records with even/odd index (file order); default all.

usage: .venv\\Scripts\\python.exe tools\\eval_extraction.py [--gold <glob>] [--split all] [--json-out <path>]
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = ROOT / "data" / "private"
SNAPSHOT = PRIVATE / "snapshot"
DEFAULT_GOLD = str(PRIVATE / "gold_annotations_*.jsonl")
DEFAULT_JSON_OUT = PRIVATE / "eval_latest.json"

KINDS = ("decision", "constraint", "issue", "implementation", "dependency", "fact")
JACCARD_MIN = 0.4
CONTAINMENT_MIN = 0.7
ACTUAL_BODY_CHARS = 300
TOP_FP = 15

_MD_MARKERS = re.compile(r"\*\*|^[ \t]*-[ \t]+|#", re.MULTILINE)
_TOKEN = re.compile(r"[^\W_]+")


def tokens(text: str) -> frozenset[str]:
    """Lowercase alphanumeric tokens after stripping markdown markers (**, leading '- ', '#')."""
    cleaned = _MD_MARKERS.sub(" ", text or "")
    return frozenset(_TOKEN.findall(cleaned.lower()))


def _similar(a: frozenset[str], b: frozenset[str]) -> bool:
    if not a or not b:
        return False
    inter = len(a & b)
    jaccard = inter / len(a | b)
    containment = inter / min(len(a), len(b))
    return jaccard >= JACCARD_MIN or containment >= CONTAINMENT_MIN


def _scores(a: frozenset[str], b: frozenset[str]) -> tuple[float, float]:
    """(jaccard, containment) used to rank candidate pairs; Jaccard first so exact-ish matches win."""
    inter = len(a & b)
    return inter / len(a | b), inter / min(len(a), len(b))


def match_items(expected: list[dict], actual: list[dict], *, kind_agnostic: bool = False) -> dict:
    """Greedy one-to-one matching of gold `expected` items to `actual` items.

    Each item is a dict with 'kind' and 'text'. Returns
    {"matched": [(expected_index, actual_index), ...], "unmatched_expected": [...],
     "unmatched_actual": [...]}. Candidate pairs are taken best score first (ties: lower indices).
    """
    exp_tok = [tokens(e.get("text", "")) for e in expected]
    act_tok = [tokens(a.get("text", "")) for a in actual]
    candidates = []
    for i, e in enumerate(expected):
        for j, a in enumerate(actual):
            if not kind_agnostic and e.get("kind") != a.get("kind"):
                continue
            if _similar(exp_tok[i], act_tok[j]):
                jac, cont = _scores(exp_tok[i], act_tok[j])
                candidates.append((-jac, -cont, i, j))
    candidates.sort()
    used_e: set[int] = set()
    used_a: set[int] = set()
    matched: list[tuple[int, int]] = []
    for _, _, i, j in candidates:
        if i in used_e or j in used_a:
            continue
        used_e.add(i)
        used_a.add(j)
        matched.append((i, j))
    matched.sort()
    return {
        "matched": matched,
        "unmatched_expected": [i for i in range(len(expected)) if i not in used_e],
        "unmatched_actual": [j for j in range(len(actual)) if j not in used_a],
    }


def prf(tp: int, fp: int, fn: int) -> dict:
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    denom = 2 * tp + fp + fn
    f1 = 2 * tp / denom if denom else None
    return {"tp": tp, "fp": fp, "fn": fn, "precision": precision, "recall": recall, "f1": f1}


def load_gold(pattern: str) -> tuple[list[str], dict[tuple[str, str], dict]]:
    files = sorted(glob.glob(pattern))
    if not files:
        raise SystemExit(f"no gold files match: {pattern}")
    gold: dict[tuple[str, str], dict] = {}
    for f in files:
        with open(f, encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                where = f"{f}:{lineno}"
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as e:
                    raise SystemExit(f"{where}: invalid JSON: {e}")
                if not isinstance(rec.get("source_ref"), str):
                    raise SystemExit(f"{where}: missing source_ref")
                key = (rec["source_ref"], rec.get("stream_key", ""))
                expected = rec.get("expected") or []
                for e in expected:
                    if e.get("kind") not in KINDS or not isinstance(e.get("text"), str) or not e["text"].strip():
                        raise SystemExit(f"{where}: bad expected entry {e!r}")
                if key in gold:
                    raise SystemExit(f"{where}: duplicate annotation for record {key!r}")
                gold[key] = {"source_ref": key[0], "stream_key": key[1], "expected": expected}
    return files, gold


def split_gold(gold: dict, split: str) -> dict:
    """Keep gold records whose index in file (insertion) order is even/odd; 'all' keeps everything."""
    if split == "all":
        return gold
    want = 0 if split == "even" else 1
    return {k: v for i, (k, v) in enumerate(gold.items()) if i % 2 == want}


def rebuild_db(db_path: Path):
    if not (SNAPSHOT / "context.db").exists():
        raise SystemExit(f"snapshot missing at {SNAPSHOT}; run tools/build_private_db.py first")
    sys.path.insert(0, str(ROOT / "src"))
    from contextos.core import open_db
    from contextos.ingest import ContextModeAdapter, TranscriptAdapter, ingest_source
    from contextos.classify import classify_pending

    db = open_db(db_path)
    ingest_source(db, ContextModeAdapter(SNAPSHOT / "context.db"), project_key="real", project_name="real")
    ingest_source(db, TranscriptAdapter(SNAPSHOT / "transcripts"), project_key="real", project_name="real")
    classify_pending(db)
    return db


def load_actual(db: sqlite3.Connection) -> dict[tuple[str, str], list[dict]]:
    # An item is credited to EVERY record it has item_evidence for (the same text can exist in both sources).
    query = """select distinct r.source_ref, r.stream_key, i.kind, i.title, i.body, i.rule_id, i.id
               from item i join item_evidence e on e.item_id = i.id
               join source_record r on r.id = e.record_id order by i.id"""
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for ref, stream, kind, title, body, rule, _id in db.execute(query):
        text = f"{title} {(body or '')[:ACTUAL_BODY_CHARS]}"
        out[(ref, stream)].append({"kind": kind, "text": text, "rule_id": rule or "(none)"})
    return out


def evaluate(gold: dict, actual: dict) -> dict:
    counts = {"strict": Counter(), "kind_agnostic": Counter()}
    per_kind = {k: Counter() for k in KINDS}
    fp_rules: Counter = Counter()
    per_record = []
    for key in sorted(gold):
        exp = gold[key]["expected"]
        acts = actual.get(key, [])
        strict = match_items(exp, acts)
        agnostic = match_items(exp, acts, kind_agnostic=True)
        for name, res in (("strict", strict), ("kind_agnostic", agnostic)):
            counts[name]["tp"] += len(res["matched"])
            counts[name]["fp"] += len(res["unmatched_actual"])
            counts[name]["fn"] += len(res["unmatched_expected"])
        for i, j in strict["matched"]:
            per_kind[exp[i]["kind"]]["tp"] += 1
        for i in strict["unmatched_expected"]:
            per_kind[exp[i]["kind"]]["fn"] += 1
        for j in strict["unmatched_actual"]:
            per_kind[acts[j]["kind"]]["fp"] += 1
            fp_rules[acts[j]["rule_id"]] += 1
        per_record.append({
            "source_ref": key[0], "stream_key": key[1],
            "actual": len(acts), "expected": len(exp),
            "tp_strict": len(strict["matched"]), "tp_kind_agnostic": len(agnostic["matched"]),
        })
    return {
        "overall": {"strict": prf(**counts["strict"]), "kind_agnostic": prf(**counts["kind_agnostic"])},
        "per_kind": {k: prf(c["tp"], c["fp"], c["fn"]) for k, c in per_kind.items()},
        "per_record": per_record,
        "top_fp_rules": [{"rule_id": r, "count": n} for r, n in fp_rules.most_common(TOP_FP)],
    }


def _f(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def render_markdown(result: dict) -> str:
    lines = ["# Extraction evaluation", ""]
    meta = result["meta"]
    lines += [
        f"- Generated: {meta['generated_at']}",
        f"- Rebuilt DB: {meta['db_records']} source records, {meta['db_items']} items",
        f"- Split: {meta['split']}",
        f"- Gold files: {len(meta['gold_files'])} ({meta['gold_pattern']})",
        f"- Annotated records: {meta['annotated_records']}, gold items: {meta['gold_items']}, "
        f"extracted items on annotated records: {meta['extracted_on_annotated']}",
        "",
        "## Overall",
        "",
        "| mode | TP | FP | FN | precision | recall | F1 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name in ("strict", "kind_agnostic"):
        o = result["overall"][name]
        lines.append(f"| {name} | {o['tp']} | {o['fp']} | {o['fn']} | {_f(o['precision'])} | "
                     f"{_f(o['recall'])} | {_f(o['f1'])} |")
    lines += ["", "## Per kind (strict)", "",
              "| kind | gold | actual | TP | precision | recall | F1 |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for kind, o in result["per_kind"].items():
        lines.append(f"| {kind} | {o['tp'] + o['fn']} | {o['tp'] + o['fp']} | {o['tp']} | "
                     f"{_f(o['precision'])} | {_f(o['recall'])} | {_f(o['f1'])} |")
    lines += ["", "## Items per annotated record", "",
              "| source_ref | stream_key | actual | expected | TP (strict) |",
              "|---|---|---:|---:|---:|"]
    for r in result["per_record"]:
        lines.append(f"| {r['source_ref']} | {r['stream_key']} | {r['actual']} | {r['expected']} | "
                     f"{r['tp_strict']} |")
    lines += ["", f"## Top {TOP_FP} false-positive rule_ids (strict)", "", "| rule_id | count |", "|---|---:|"]
    lines += [f"| {r['rule_id']} | {r['count']} |" for r in result["top_fp_rules"]] or ["| (none) | 0 |"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gold", default=DEFAULT_GOLD, help="glob of gold JSONL files")
    ap.add_argument("--json-out", default=str(DEFAULT_JSON_OUT), help="where to write the JSON report")
    ap.add_argument("--split", choices=("even", "odd", "all"), default="all",
                    help="score only gold records with even/odd index in file order")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    gold_files, gold = load_gold(args.gold)
    gold = split_gold(gold, args.split)
    tmpdir = Path(tempfile.mkdtemp(prefix="eval_extraction_"))
    db = None
    try:
        db = rebuild_db(tmpdir / "eval.db")
        db_records = db.execute("select count(*) from source_record").fetchone()[0]
        db_items = db.execute("select count(*) from item").fetchone()[0]
        actual = load_actual(db)
    finally:
        if db is not None:
            db.close()
        shutil.rmtree(tmpdir, ignore_errors=True)

    result = evaluate(gold, actual)
    result["meta"] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "gold_pattern": args.gold,
        "split": args.split,
        "gold_files": gold_files,
        "db_records": db_records,
        "db_items": db_items,
        "annotated_records": len(gold),
        "gold_items": sum(len(g["expected"]) for g in gold.values()),
        "extracted_on_annotated": sum(len(actual.get(k, [])) for k in gold),
    }
    out = Path(args.json_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(render_markdown(result))
    print(f"JSON written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
