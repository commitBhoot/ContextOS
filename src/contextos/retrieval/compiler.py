"""Context compiler: budget packing, 3-way dedup, six sections, [ctx:...] refs (01-architecture 5)."""
from __future__ import annotations

import math
import sqlite3
import time
from dataclasses import dataclass, field, replace
from functools import cmp_to_key

from contextos.core.tokens import ESTIMATOR, estimate_tokens

from .items import TEXT_CAP, ctx_ref, item_id, src_for, to_item
from .log import update_compile_log, write_compile_log
from .router import Candidate, RouteResult, row
from .util import jaccard, jdumps, nbytes, norm_text, sentence_truncate, sha256, shingles, to_day, trunc_marker

SECTION_ORDER = ["project", "decisions", "issues", "changes", "history", "warnings"]
SECTION_TITLES = {
    "project": "Project", "decisions": "Constraints and active decisions", "issues": "Open issues / current work",
    "changes": "Recent changes", "history": "Relevant history", "warnings": "Conflicts and stale warnings",
}
SECTION_PCT = {"project": 0.03, "decisions": 0.25, "issues": 0.20, "changes": 0.20, "history": 0.25, "warnings": 0.05}
DEFAULT_BUDGET = 4000
MIN_ENTRY_TOKENS = 40
ALL_INCLUDE = ["summary", "decisions", "history", "changes", "sessions"]
SERIAL_BYTES_CAP = 32 * 1024


@dataclass(eq=False)
class Entry:
    section: str
    cand: Candidate | None
    text: str
    ref: str
    tier: str            # extracted | generated
    flags: list = field(default_factory=list)
    score: float = 0
    id: str = ""


@dataclass
class CompileResult:
    project_id: int
    sections: list       # [{"name","title","entries": [Entry]}]
    tokens_estimated: int
    token_estimator: str
    truncated: bool
    compile_id: str
    log_id: int
    omitted: int
    dedup: dict          # {"exact","near","coveredSummaries"}
    response: dict


def _tok(s: str) -> int:
    return estimate_tokens(s)


def line_of(e: Entry) -> str:
    return f"- {'(generated) ' if e.tier == 'generated' else ''}{e.text} {e.ref}"


def _item_for(e: Entry, project: dict) -> dict:
    if e.cand is None:
        return {"id": e.id, "tier": "generated", "cat": [], "score": 1, "ref": f"project:{project['project_key'][:8]}", "ts": "",
                "text": trunc_marker(f"[gen] {e.text}", TEXT_CAP), "cref": e.ref}
    it = to_item(e.cand, text=e.text, score=e.score)
    it["cref"] = e.ref
    if e.section == "warnings":
        it["id"] = e.id   # warning entries are distinct from the item they annotate
    return it


def build_response(db: sqlite3.Connection | None, project: dict, secs: list, *, format: str, task_cats: list, omitted: int,
                   budget: int, used: int, log_id: str, warn: list | None = None, with_src: bool = False) -> dict:
    """Final response object for either format (also used with a worst-case placeholder for budget checks)."""
    base: dict = {"v": "1", "task_cats": task_cats}
    if format == "markdown":
        lines = [f"# ContextOS context: {project['name']}"]
        for s in secs:
            if s["entries"]:
                lines += ["", f"## {s['title']}", *[line_of(e) for e in s["entries"]]]
        base["md"] = "\n".join(lines)
    else:
        out = []
        for s in secs:
            if not s["entries"]:
                continue
            items = []
            for e in s["entries"]:
                it = _item_for(e, project)
                if with_src and db is not None and e.cand is not None:
                    src = src_for(db, e.cand)
                    if src:
                        it["src"] = src
                items.append(it)
            out.append({"name": s["name"], "items": items})
        base["sections"] = out
    base["omitted"] = {"n": omitted, "hint": "search_project_context for more; retrieve_session for raw drill-down"}
    base["tok"] = {"used": used, "budget": budget, "est": True, "estimator": ESTIMATOR}
    base["log_id"] = log_id
    if warn:
        base["warn"] = warn
    return base


def _section_of(c: Candidate) -> str | None:
    if c.type == "summary":
        return "history"
    if c.status == "superseded":
        return None
    if c.kind in ("constraint", "decision"):
        return "decisions"
    if c.kind == "issue" and c.status == "open":
        return "issues"
    if c.kind == "implementation":
        return "changes"
    return "history"


def _allowed(sec: str, c: Candidate, inc: set) -> bool:
    if c.type == "summary":
        return ("sessions" in inc) if c.scope == "session" else ("summary" in inc)
    if sec == "decisions":
        return "decisions" in inc
    if sec == "changes":
        return "changes" in inc
    return "history" in inc


def _dedupe(cands: list[Candidate], stats: dict) -> list[Candidate]:
    """Three-way dedup, steps 1 and 2 (step 3, covered summaries, runs after item selection)."""
    kept: list[list] = []   # [cand, hash, shingles]
    seen: set[str] = set()

    def better(a: Candidate, b: Candidate) -> bool:
        return a.auth > b.auth if a.auth != b.auth else a.ts > b.ts

    for c in cands:
        if c.key in seen:
            stats["exact"] += 1
            continue
        seen.add(c.key)
        norm = norm_text(c.text)
        h = sha256(norm)
        sh = shingles(norm)
        dup_idx, kind = -1, "near"
        for i, k in enumerate(kept):
            if k[1] == h:
                dup_idx, kind = i, "exact"
                break
            if jaccard(sh, k[2]) >= 0.8:
                dup_idx, kind = i, "near"
                break
        if dup_idx < 0:
            kept.append([c, h, sh])
            continue
        stats[kind] += 1
        if better(c, kept[dup_idx][0]):
            kept[dup_idx] = [c, h, sh]
    return [k[0] for k in kept]


def warning_text(c: Candidate) -> str | None:
    i = item_id(c)
    if c.superseded_by:
        return f"stale: {i} superseded by {','.join(f'it_{x}' for x in c.superseded_by)}: {c.title}"
    if c.status == "superseded":
        return f"stale: {i} marked superseded: {c.title}"
    if c.conflicts:
        return f"conflict: {i} conflicts with {','.join(f'it_{x}' for x in c.conflicts)}: {c.title}"
    return None


def _project_header(db: sqlite3.Connection, p: dict) -> dict:
    act = row(db, "SELECT MAX(last_activity_at) AS t FROM session WHERE project_id = ?", [p["id"]])
    srcs = [dict(r) for r in db.execute("SELECT id, adapter FROM source WHERE project_id = ? AND enabled = 1", [p["id"]]).fetchall()]
    warn: list[str] = []
    health = []
    for s in srcs:
        r = row(db, "SELECT status, started_at FROM ingest_run WHERE source_id = ? ORDER BY started_at DESC LIMIT 1", [s["id"]])
        if r and r["status"] in ("failed", "refused"):
            warn.append(f"ingest_{r['status']}:{s['adapter']}")
        health.append(f"{s['adapter']}={r['status'] if r else 'never'}")
    t = act["t"] if act else None
    text = f"{p['name']}{' (' + p['root_path'] + ')' if p['root_path'] else ''}; last activity {to_day(t) if t else 'n/a'}; sources: {', '.join(health) or 'none'}"
    return {"text": text, "ts": t or 0, "warn": warn}


def compile(db: sqlite3.Connection, route_result: RouteResult, *, budget_tokens: int | None = None, format: str | None = None,  # noqa: A001
            now: float, include: list | None = None, tool: str | None = None, args=None, caller: str | None = None,
            task_cats: list | None = None, extra_warn: list | None = None) -> CompileResult:
    t0 = time.perf_counter()
    budget = budget_tokens if budget_tokens is not None else DEFAULT_BUDGET
    fmt = format or "markdown"
    project = route_result.project
    inc = set(include if include is not None else ALL_INCLUDE)
    cats_ = task_cats if task_cats is not None else route_result.categories
    stats = {"exact": 0, "near": 0, "coveredSummaries": 0}
    warnings: list[str] = list(extra_warn or [])

    # Compiler never emits raw records: candidates of tier raw are ignored.
    pool = [c for c in route_result.candidates if c.tier != "raw"]
    warn_cands = [c for c in pool if c.type == "item" and warning_text(c) and ("stale" in c.flags or "conflict" in c.flags)]
    main_pool = _dedupe([c for c in pool if _section_of(c) is not None], stats)

    def sec_header_cost(s: str) -> int:
        return _tok(f"\n## {SECTION_TITLES[s]}\n") + 1

    def cost_of(e: Entry) -> int:
        return _tok(line_of(e)) + 1 if fmt == "markdown" else _tok(jdumps(_item_for(e, project))) + 1

    def mk_entry(c: Candidate, section: str, text: str | None = None) -> Entry:
        too_long = len(c.text) > TEXT_CAP
        return Entry(section=section, cand=c, text=text if text is not None else (sentence_truncate(c.text, TEXT_CAP) if too_long else c.text),
                     ref=ctx_ref(project, c), tier="generated" if c.tier == "generated" else "extracted",
                     flags=["truncated"] if too_long and text is None else [], score=c.score, id=item_id(c))

    title_cost = _tok(f"# ContextOS context: {project['name']}") + 2
    usable = math.floor(budget * 0.95)            # 5% reserved for headers / references / envelope
    envelope_reserve = 60 if fmt == "markdown" else 80
    remaining = max(0, usable - title_cost - envelope_reserve)

    chosen: dict[str, list[Entry]] = {s: [] for s in SECTION_ORDER}
    used: dict[str, int] = {s: 0 for s in SECTION_ORDER}
    included_item_ids: set[int] = set()
    picked: set[str] = set()

    def try_add(e: Entry, cap: float) -> bool:
        """Try to add `e` within `cap`; truncate at a sentence boundary but never below MIN_ENTRY_TOKENS."""
        nonlocal remaining
        hdr = 0 if chosen[e.section] else sec_header_cost(e.section)
        cost = cost_of(e) + hdr
        if cost > cap or cost > remaining:
            limit = min(cap, remaining)
            overhead = cost_of(replace(e, text="")) + hdr
            max_chars = math.floor((limit - overhead) * 3.5) - 2
            cut: Entry | None = None
            while max_chars > 0:
                t = sentence_truncate(e.text, max_chars)
                if _tok(t) < MIN_ENTRY_TOKENS:
                    break
                cand = replace(e, text=t, flags=[*e.flags, "truncated"])
                if cost_of(cand) + hdr <= limit:
                    cut = cand
                    break
                max_chars -= 8
            if cut is None:
                return False
            e = cut
            cost = cost_of(e) + hdr
        chosen[e.section].append(e)
        used[e.section] += cost
        remaining -= cost
        picked.add(e.id)
        if e.cand is not None and e.cand.type == "item":
            included_item_ids.add(e.cand.id)
        return True

    # project header (generated by ContextOS from project/session/ingest tables)
    if "summary" in inc:
        h = _project_header(db, project)
        warnings.extend(h["warn"])
        he = Entry(section="project", cand=None, text=h["text"],
                   ref=f"[ctx:{project['project_key'][:8]}/-#p:{project['id']}@{to_day(now)} generated]",
                   tier="generated", flags=[], score=1, id=f"pj_{project['id']}")
        try_add(he, max(math.floor(usable * SECTION_PCT["project"]), 60))

    # warnings first (always included if any exist, max 3, still within the total budget)
    w_entries: list[Entry] = []
    if "decisions" in inc:
        warn_cands.sort(key=lambda c: -c.score)
        w_entries = [Entry(section="warnings", cand=c, text=warning_text(c), ref=ctx_ref(project, c),
                           tier="generated" if c.tier == "generated" else "extracted",
                           flags=["stale" if "stale" in c.flags else "conflict"], score=c.score, id=f"w_{item_id(c)}")
                     for c in warn_cands[:3]]
    for w in w_entries:
        try_add(w, max(math.floor(usable * SECTION_PCT["warnings"]), 60))

    def by_section(sec: str, summaries_too: bool) -> list[Entry]:
        return [mk_entry(c, sec) for c in main_pool
                if _section_of(c) == sec and _allowed(sec, c, inc) and (summaries_too or c.type != "summary")]

    def density_cmp(a: Entry, b: Entry) -> float:
        d = b.score / (cost_of(b) or 1) - a.score / (cost_of(a) or 1)
        return d if d != 0 else b.score - a.score

    # pass 1: per section by value density, unused cap flows forward
    carry = 0
    leftovers: list[Entry] = []
    for sec in ("decisions", "issues", "changes", "history"):
        cap = math.floor(usable * SECTION_PCT[sec]) + carry
        before = used[sec]
        for e in sorted(by_section(sec, False), key=cmp_to_key(density_cmp)):
            if not try_add(e, cap - (used[sec] - before)):
                leftovers.append(e)
        carry = max(0, cap - (used[sec] - before))
    # summaries: dropped when every item they were derived from is already included (dedup rule 3)
    summary_entries = sorted((e for e in by_section("history", True) if e.cand.type == "summary"), key=lambda e: -e.score)
    for e in summary_entries:
        ins = db.execute("SELECT input_id AS id FROM summary_input WHERE summary_id = ? AND input_type = 'item'", [e.cand.id]).fetchall()
        if len(ins) > 0 and all(x["id"] in included_item_ids for x in ins):
            stats["coveredSummaries"] += 1
            continue
        if not try_add(e, math.floor(usable * SECTION_PCT["history"]) + carry):
            leftovers.append(e)
    # pass 2: fill leftover budget with highest absolute score
    for e in sorted((x for x in leftovers if x.id not in picked), key=lambda x: -x.score):
        if remaining <= 0:
            break
        try_add(e, remaining)

    # assemble + verify the real serialized response fits (remove lowest-score entries until it does)
    placeholder_log = "cl_9999999"

    def secs() -> list[dict]:
        return [{"name": n, "title": SECTION_TITLES[n], "entries": chosen[n]} for n in SECTION_ORDER]

    def placeholder() -> str:
        return jdumps(build_response(None, project, secs(), format=fmt, task_cats=cats_, omitted=99999, budget=budget,
                                     used=99999, log_id=placeholder_log, warn=[*warnings, "budget_truncated"]))

    guard = 0
    while True:
        s = placeholder()
        if not (_tok(s) > budget or nbytes(s) > SERIAL_BYTES_CAP) or guard >= 1000:
            break
        guard += 1
        worst: Entry | None = None
        ws: str | None = None
        for n in SECTION_ORDER:
            for e in chosen[n]:
                if e.section != "project" and (worst is None or e.score < worst.score):
                    worst, ws = e, n
        if worst is None or ws is None:
            if chosen["project"]:
                chosen["project"] = []
                continue
            break
        chosen[ws] = [e for e in chosen[ws] if e is not worst]

    included_entries = [e for n in SECTION_ORDER for e in chosen[n]]
    included_keys = {e.cand.key for e in included_entries if e.cand is not None and e.section != "warnings"}
    omitted = max(0, len(pool) - len(included_keys))
    truncated = omitted > 0 or any("truncated" in e.flags for e in included_entries)
    if omitted > 0:
        warnings.append("budget_truncated")

    log_id = write_compile_log(
        db, project_id=project["id"], tool=tool or "compile_agent_context", caller=caller, args=args if args is not None else {},
        route={"intent": route_result.intent, "categories": route_result.categories, "weightsHash": route_result.trace["weightsHash"],
               "counts": route_result.trace["counts"], "dedup": stats, "omitted": omitted},
        budget=budget, out_tokens=0,
        included=[{"type": e.cand.type, "id": e.cand.id, "tier": e.cand.tier} for e in included_entries if e.cand is not None],
        latency_ms=0, status="ok" if any(e.cand is not None for e in included_entries) else "empty", now=now)
    log_str = f"cl_{log_id}"
    sections = secs()
    response = build_response(db, project, sections, format=fmt, task_cats=cats_, omitted=omitted, budget=budget, used=0,
                              log_id=log_str, warn=warnings, with_src=True)
    # src ids can add size: re-check, falling back to no src
    used1 = _tok(jdumps(response))
    if used1 > budget:
        response = build_response(db, project, sections, format=fmt, task_cats=cats_, omitted=omitted, budget=budget, used=0,
                                  log_id=log_str, warn=warnings)
        used1 = _tok(jdumps(response))
    response["tok"]["used"] = used1
    used1 = _tok(jdumps(response))
    response["tok"]["used"] = used1
    total_bytes = nbytes(jdumps(response))
    update_compile_log(db, log_id, out_tokens=used1, nbytes=total_bytes,
                       latency_ms=round((time.perf_counter() - t0) * 1000, 2))

    return CompileResult(project["id"], sections, used1, ESTIMATOR, truncated, log_str, log_id, omitted, stats, response)
