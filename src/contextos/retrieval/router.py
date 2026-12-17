"""Routing: project resolution, intent -> category weights, candidate gathering, ranking (01-architecture 4)."""
from __future__ import annotations

import copy
import hashlib
import math
import os
import re
import sqlite3
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import ContextError
from .util import clamp01, jdumps, sha256

# ---------------------------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------------------------
INTENTS = ("resume", "implement", "debug", "design", "review", "research", "test", "general")


@dataclass
class RankingConfig:
    weights: dict = field(default_factory=lambda: {"rel": 0.40, "rec": 0.25, "auth": 0.20, "dep": 0.15})
    intent_weights: dict = field(default_factory=dict)
    half_life_days: dict = field(default_factory=lambda: {
        "decision": 60, "constraint": 90, "issue": 7, "implementation": 14, "fact": 30, "dependency": 30,
        "summary": 30, "raw": 14, "default": 30})
    tier_weight: dict = field(default_factory=lambda: {"extracted": 1.0, "generated": 0.7, "raw": 0.8})
    status_weight: dict = field(default_factory=lambda: {"open": 1.0, "resolved": 0.6, "superseded": 0.1})
    relation_weight: dict = field(default_factory=lambda: {
        "depends_on": 1.0, "implements": 0.7, "mentions": 0.3, "same_topic": 0.3, "continues": 0.3,
        "derived_from": 0.3, "resolves": 0.3})
    intent_categories: dict = field(default_factory=lambda: {
        "resume": {"decisions": 1.0, "planning": 0.8, "development": 0.7, "debugging": 0.5},
        "implement": {"development": 1.0, "architecture": 0.6, "testing": 0.5, "decisions": 0.4},
        "debug": {"debugging": 1.0, "testing": 0.6, "development": 0.5, "decisions": 0.3},
        "design": {"architecture": 1.0, "decisions": 1.0, "planning": 0.6, "research": 0.3},
        "review": {"development": 0.8, "testing": 0.6, "decisions": 0.5, "architecture": 0.4},
        "research": {"research": 1.0, "architecture": 0.5, "decisions": 0.4, "planning": 0.3},
        "test": {"testing": 1.0, "development": 0.6, "debugging": 0.5},
        "general": {"general": 1.0, "decisions": 0.5, "development": 0.5, "architecture": 0.4, "planning": 0.3},
    })
    min_category_weight: float = 0.3
    uncategorised_weight: float = 0.2
    stale_penalty: float = 0.5
    conflict_penalty: float = 0.3


def _snake(k: str) -> str:
    return re.sub(r"([A-Z])", lambda m: "_" + m.group(1).lower(), k)


def _check_weights(w: dict, where: str) -> None:
    vals = [w.get("rel"), w.get("rec"), w.get("auth"), w.get("dep")]
    ok = all(isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 for x in vals)
    if not ok or abs(sum(vals) - 1) > 1e-6:
        raise ContextError("INVALID_ARGUMENT", f"ranking weights ({where}) must be >= 0 and sum to 1")


def make_config(over: dict | RankingConfig | None = None) -> RankingConfig:
    """Merge overrides over defaults and validate (weights must sum to 1). Accepts snake_case or camelCase keys."""
    if isinstance(over, RankingConfig):
        over = {f: getattr(over, f) for f in over.__dataclass_fields__}
    o = {_snake(k): v for k, v in (over or {}).items()}
    cfg = RankingConfig()
    for k, v in o.items():
        if k not in cfg.__dataclass_fields__:
            raise ContextError("INVALID_ARGUMENT", f"unknown config key {k}")
        if k in ("weights", "half_life_days", "tier_weight", "status_weight", "relation_weight", "intent_categories"):
            getattr(cfg, k).update(copy.deepcopy(v or {}))
        elif k == "intent_weights":
            cfg.intent_weights = {i: dict(w) for i, w in (v or {}).items()}
        else:
            setattr(cfg, k, v)
    _check_weights(cfg.weights, "default")
    for k, w in cfg.intent_weights.items():
        _check_weights(w, k)
    return cfg


def weights_hash(cfg: RankingConfig) -> str:
    return sha256(jdumps([cfg.weights, cfg.intent_weights, cfg.half_life_days]))[:12]


# ---------------------------------------------------------------------------------------------
# Project identification (4.1). Never falls back to "all projects".
# ---------------------------------------------------------------------------------------------
_git_cache: dict[str, str | None] = {}


def default_git_common_dir(cwd: str) -> str | None:
    if cwd in _git_cache:
        return _git_cache[cwd]
    out: str | None = None
    try:
        r = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=cwd, capture_output=True, text=True,
                           timeout=2, stdin=subprocess.DEVNULL, check=True).stdout.strip()
        out = os.path.normpath(os.path.join(cwd, r)) if r else None
    except (OSError, subprocess.SubprocessError):
        out = None
    _git_cache[cwd] = out
    return out


def project_keys_for_common_dir(d: str) -> list[str]:
    """Context Mode project key rule: sha256(git common dir)[0:16]. Tries a few path spellings."""
    variants = dict.fromkeys([d, d.replace("\\", "/"), d.replace("/", "\\"), d.replace("\\", "/").lower()])
    return [hashlib.sha256(v.encode("utf-8")).hexdigest()[:16] for v in variants]


def _norm_path(p: str) -> str:
    s = re.sub(r"/+$", "", p.replace("\\", "/"))
    if re.match(r"^[a-z]:", s, re.I):
        s = s.lower()
    return s


_PROJECT_COLS = "id, project_key, name, root_path"


def rows(db: sqlite3.Connection, sql: str, params: Any = ()) -> list[dict]:
    return [dict(r) for r in db.execute(sql, list(params)).fetchall()]


def row(db: sqlite3.Connection, sql: str, params: Any = ()) -> dict | None:
    r = db.execute(sql, list(params)).fetchone()
    return dict(r) if r is not None else None


def lookup_project(db: sqlite3.Connection, ref: str | int) -> dict | None:
    s = str(ref)
    rs = rows(db, f"SELECT {_PROJECT_COLS} FROM project WHERE id = ? OR project_key = ? OR name = ?",
              [int(s) if re.fullmatch(r"\d+", s) else -1, s, s])
    if len(rs) > 1:
        raise ContextError("INVALID_ARGUMENT", f"project reference '{s}' is ambiguous", "use project id")
    return rs[0] if rs else None


def resolve_project(db: sqlite3.Connection, *, project_id: str | int | None = None, bound_project: str | int | None = None,
                    cwd: str | None = None, project_key: str | None = None, allow: list | None = None,
                    git_common_dir: Callable[[str], str | None] | None = None) -> dict:
    allow_ids: set[int] | None = None
    if allow is not None:
        allow_ids = set()
        for a in allow:
            p0 = lookup_project(db, a)
            if p0 is not None:
                allow_ids.add(p0["id"])
    p: dict | None = None
    explicit = project_id if project_id is not None else bound_project
    if explicit is not None and explicit != "":
        p = lookup_project(db, explicit)
        if p is None:
            raise ContextError("PROJECT_NOT_FOUND", "unknown project", "check project id or slug")
    else:
        all_ = rows(db, f"SELECT {_PROJECT_COLS} FROM project WHERE archived_at IS NULL")
        if cwd:
            gd = (git_common_dir or default_git_common_dir)(cwd)
            if gd:
                keys = set(project_keys_for_common_dir(gd))
                p = next((x for x in all_ if x["project_key"] in keys), None)
            if p is None:
                c = _norm_path(cwd)
                best = -1
                for x in all_:
                    if not x["root_path"]:
                        continue
                    root = _norm_path(x["root_path"])
                    if (c == root or c.startswith(root + "/")) and len(root) > best:
                        best = len(root)
                        p = x
        if p is None and project_key:
            p = next((x for x in all_ if x["project_key"] == project_key), None)
        if p is None:
            names = [x["name"] for x in all_ if allow_ids is None or x["id"] in allow_ids][:20]
            raise ContextError("UNKNOWN_PROJECT", "could not identify a project; refusing to search all projects",
                               f"candidates: {', '.join(names)}" if names else "pass project explicitly")
    if allow_ids is not None and p["id"] not in allow_ids:
        raise ContextError("PROJECT_FORBIDDEN", "project not in allow-list")
    return p


# ---------------------------------------------------------------------------------------------
# Intent detection (4.2) and category weights (4.3)
# ---------------------------------------------------------------------------------------------
_F = re.A | re.I
INTENT_RULES: list[tuple[str, re.Pattern]] = [
    ("resume", re.compile(r"\b(continue|where were we|pick up|resume|carry on|what was i doing)\b", _F)),
    ("debug", re.compile(r"\b(error|errors|exception|stack ?trace|traceback|fails?|failed|failing|failure|bug|crash(es|ed)?|broken|exit code|segfault|panic)\b", _F)),
    ("design", re.compile(r"\b(architecture|architectural|design|should we|approach|trade-?offs?|decision|decide)\b", _F)),
    ("implement", re.compile(r"\b(add|implement|build|refactor|create|write|extend|support|fix)\b|\.(ts|js|py|rs|go|java|sql|json|md|tsx|jsx)\b|[\w-]+/[\w./-]+", _F)),
    ("test", re.compile(r"\b(tests?|testing|coverage|spec|assert(ion)?s?)\b", _F)),
    ("review", re.compile(r"\b(review|diff|pr|pull request)\b", _F)),
    ("research", re.compile(r"\b(compare|options|docs|documentation|alternatives|research)\b|https?://", _F)),
]


def detect_intent(tool: str, query: str | None = None) -> str:
    if tool == "get_architecture_decisions":
        return "design"
    if tool == "get_recent_changes":
        return "implement"
    q = (query or "").strip()
    if tool == "compile_agent_context" and not q:
        return "resume"
    for intent, rx in INTENT_RULES:
        if rx.search(q):
            return intent
    return "general"


def category_weights(intent: str, cfg: RankingConfig) -> dict:
    return cfg.intent_categories.get(intent) or {}


def select_categories(w: dict, cfg: RankingConfig) -> list[str]:
    return [c for c, x in sorted(((c, x) for c, x in w.items() if x >= cfg.min_category_weight), key=lambda t: -t[1])]


# ---------------------------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------------------------
@dataclass(eq=False)
class Candidate:
    key: str
    type: str                      # item | summary | record
    id: int
    kind: str
    tier: str
    status: str
    title: str
    text: str
    confidence: float
    ts: float
    first_seen: float
    last_seen: float
    updated_at: float
    session_id: int | None = None
    session_ext: str | None = None
    adapter: str | None = None
    source_ref: str | None = None
    path: str | None = None
    record_id: int | None = None
    cats: list = field(default_factory=list)       # [{"category", "confidence"}]
    bm25: float | None = None                      # positive = better
    origins: set = field(default_factory=set)
    scope: str | None = None
    scope_ref: str | None = None
    rel: float = 0
    rec: float = 0
    auth: float = 0
    dep: float = 0
    penalty: float = 0
    score: float = 0
    flags: list = field(default_factory=list)
    supersedes: list = field(default_factory=list)
    superseded_by: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)


_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "it", "we", "i", "do", "did", "how", "why",
         "what", "with", "this", "that", "be", "are", "was", "at", "by", "as", "from"}


def fts_query(q: str | None) -> str | None:
    """Safe FTS5 MATCH expression: quoted terms joined with OR (bm25 does the ranking)."""
    if not q:
        return None
    terms = [t for t in dict.fromkeys(re.findall(r"\w+", q.lower())) if len(t) > 1 and t not in _STOP][:12]
    return " OR ".join(f'"{t}"' for t in terms) if terms else None


ITEM_COLS = """i.id AS id, i.kind AS kind, i.tier AS tier, i.status AS status, i.title AS title, i.body AS body,
  i.confidence AS confidence, i.primary_record_id AS record_id, s.id AS session_id, s.external_session_id AS sess_ext,
  src.adapter AS adapter, r.source_ref AS source_ref, r.path AS path,
  COALESCE(r.occurred_at, i.first_seen_at) AS ts, i.first_seen_at AS first_seen, i.last_seen_at AS last_seen, i.updated_at AS updated_at"""
ITEM_JOINS = """LEFT JOIN source_record r ON r.id = i.primary_record_id AND r.project_id = i.project_id
  LEFT JOIN session s ON s.id = COALESCE(i.session_id, r.session_id) AND s.project_id = i.project_id
  LEFT JOIN source src ON src.id = r.source_id"""
ITEM_SELECT = f"SELECT {ITEM_COLS} FROM item i {ITEM_JOINS}"
ITEM_FTS_SELECT = f"SELECT {ITEM_COLS}, bm25(item_fts) AS b FROM item_fts JOIN item i ON i.id = item_fts.rowid {ITEM_JOINS}"


def marks(n: int) -> str:
    return ",".join(["?"] * n)


def _nn(x: Any) -> Any:
    return None if x is None else x


def item_candidate(r: dict, origin: str) -> Candidate:
    body = "" if r.get("body") is None else str(r["body"])
    title = str(r["title"])
    return Candidate(
        key=f"item:{r['id']}", type="item", id=int(r["id"]), kind=str(r["kind"]), tier=r["tier"], status=str(r["status"]),
        title=title, text=f"{title}: {body}" if body else title, confidence=float(r["confidence"]),
        ts=r["ts"], first_seen=r["first_seen"], last_seen=r["last_seen"], updated_at=r["updated_at"],
        session_id=r.get("session_id"), session_ext=r.get("sess_ext"), adapter=r.get("adapter"),
        source_ref=r.get("source_ref"), path=r.get("path"), record_id=r.get("record_id"),
        bm25=None if r.get("b") is None else -float(r["b"]), origins={origin},
    )


def summary_candidate(r: dict, origin: str) -> Candidate:
    body = str(r["body"])
    ca = r["created_at"]
    return Candidate(
        key=f"summary:{r['id']}", type="summary", id=int(r["id"]), kind="summary", tier="generated", status="current",
        title=body[:80], text=body, confidence=1, ts=ca, first_seen=ca, last_seen=ca, updated_at=ca,
        session_ext=str(r["scope_ref"]) if r["scope"] == "session" else None,
        bm25=None if r.get("b") is None else -float(r["b"]), origins={origin},
        scope=str(r["scope"]), scope_ref=str(r["scope_ref"]),
    )


def record_candidate(r: dict, origin: str) -> Candidate:
    text = f"[raw {r['kind']}{' ' + r['path'] if r.get('path') else ''}] use retrieve_session for the body"
    ts = r["ts"]
    return Candidate(
        key=f"record:{r['id']}", type="record", id=int(r["id"]), kind=str(r["kind"]), tier="raw", status="open",
        title=text, text=text, confidence=1, ts=ts, first_seen=ts, last_seen=ts, updated_at=ts,
        session_id=r.get("session_id"), session_ext=r.get("sess_ext"), adapter=r.get("adapter"),
        source_ref=str(r["source_ref"]), path=r.get("path"), record_id=int(r["id"]),
        bm25=None if r.get("b") is None else -float(r["b"]), origins={origin},
    )


def _merge(m: dict[str, Candidate], c: Candidate) -> None:
    e = m.get(c.key)
    if e is None:
        m[c.key] = c
        return
    e.origins |= c.origins
    if c.bm25 is not None and (e.bm25 is None or c.bm25 > e.bm25):
        e.bm25 = c.bm25


def gather(db: sqlite3.Connection, *, project_id: int, query: str | None = None, tiers: list[str],
           categories: list[str] | None = None, selected_cats: list[str] | None = None,
           since: float | None = None, until: float | None = None, kinds: list[str] | None = None,
           statuses: list[str] | None = None, sources: dict | None = None, fts_limit: int | None = None,
           recent_limit: int | None = None, always_cap: int | None = None) -> list[Candidate]:
    """Candidate generation (4.4). Every query is project-scoped in SQL and driven by an index or an FTS MATCH."""
    sources = sources or {}
    out_map: dict[str, Candidate] = {}
    item_tiers = [t for t in tiers if t != "raw"]
    cats = categories if categories else None

    def item_filter(params: list, sel_cats: list[str] | None) -> str:
        w = ""
        if item_tiers:
            w += f" AND i.tier IN ({marks(len(item_tiers))})"
            params.extend(item_tiers)
        if kinds:
            w += f" AND i.kind IN ({marks(len(kinds))})"
            params.extend(kinds)
        if statuses:
            w += f" AND i.status IN ({marks(len(statuses))})"
            params.extend(statuses)
        if since is not None:
            w += " AND i.last_seen_at >= ?"
            params.append(since)
        if until is not None:
            w += " AND i.first_seen_at <= ?"
            params.append(until)
        if sel_cats:
            w += f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = i.primary_record_id AND c.category IN ({marks(len(sel_cats))}))"
            params.extend(sel_cats)
        return w

    match = fts_query(query) if sources.get("fts") else None
    if match:
        lim = fts_limit if fts_limit is not None else 200
        if item_tiers:
            params: list = [match, project_id]
            sql = f"{ITEM_FTS_SELECT} WHERE item_fts MATCH ? AND i.project_id = ?{item_filter(params, cats)} ORDER BY b LIMIT ?"
            for r in rows(db, sql, params + [lim]):
                _merge(out_map, item_candidate(r, "fts"))
        if "generated" in item_tiers and kinds is None:
            params = [match, project_id]
            w = ""
            if since is not None:
                w += " AND m.created_at >= ?"
                params.append(since)
            if until is not None:
                w += " AND m.created_at <= ?"
                params.append(until)
            if cats:
                w += f" AND m.scope = 'category' AND m.scope_ref IN ({marks(len(cats))})"
                params.extend(cats)
            sql = f"""SELECT m.id AS id, m.scope AS scope, m.scope_ref AS scope_ref, m.body AS body, m.created_at AS created_at, bm25(summary_fts) AS b
        FROM summary_fts JOIN summary m ON m.id = summary_fts.rowid WHERE summary_fts MATCH ? AND m.project_id = ? AND m.is_current = 1{w} ORDER BY b LIMIT ?"""
            for r in rows(db, sql, params + [lim]):
                _merge(out_map, summary_candidate(r, "fts"))
        if "raw" in tiers:
            params = [match, project_id]
            w = ""
            if since is not None:
                w += " AND r.occurred_at >= ?"
                params.append(since)
            if until is not None:
                w += " AND r.occurred_at <= ?"
                params.append(until)
            if cats:
                w += f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = r.id AND c.category IN ({marks(len(cats))}))"
                params.extend(cats)
            sql = f"""SELECT r.id AS id, r.kind AS kind, r.path AS path, r.source_ref AS source_ref, r.occurred_at AS ts,
          s.id AS session_id, s.external_session_id AS sess_ext, src.adapter AS adapter, bm25(record_fts) AS b
        FROM record_fts JOIN source_record r ON r.id = record_fts.rowid
        LEFT JOIN session s ON s.id = r.session_id AND s.project_id = r.project_id LEFT JOIN source src ON src.id = r.source_id
        WHERE record_fts MATCH ? AND r.project_id = ?{w} ORDER BY b LIMIT ?"""
            for r in rows(db, sql, params + [lim]):
                _merge(out_map, record_candidate(r, "fts"))

    if sources.get("recent") and item_tiers:
        sel = cats or (selected_cats if selected_cats else None)
        params = [project_id]
        sql = f"{ITEM_SELECT} WHERE i.project_id = ? AND i.status = 'open'{item_filter(params, sel)} ORDER BY i.updated_at DESC LIMIT ?"
        for r in rows(db, sql, params + [recent_limit if recent_limit is not None else 100]):
            _merge(out_map, item_candidate(r, "recent"))

    if sources.get("summaries") and "generated" in item_tiers:
        q1 = """SELECT m.id AS id, m.scope AS scope, m.scope_ref AS scope_ref, m.body AS body, m.created_at AS created_at
      FROM summary m WHERE m.project_id = ? AND m.scope = ? AND m.is_current = 1 ORDER BY m.created_at DESC LIMIT ?"""
        for r in rows(db, q1, [project_id, "project", 1]):
            _merge(out_map, summary_candidate(r, "summary"))
        for r in rows(db, q1, [project_id, "session", 5]):
            _merge(out_map, summary_candidate(r, "summary"))

    if sources.get("always") and item_tiers:
        cap = always_cap if always_cap is not None else 30
        found: list[Candidate] = []
        for kind in ("constraint", "decision"):
            for status in ("open", "resolved"):
                params = [project_id, kind, status]
                w = f" AND i.tier IN ({marks(len(item_tiers))})"
                params.extend(item_tiers)
                if cats:
                    w += f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = i.primary_record_id AND c.category IN ({marks(len(cats))}))"
                    params.extend(cats)
                sql = f"{ITEM_SELECT} WHERE i.project_id = ? AND i.kind = ? AND i.status = ?{w} ORDER BY i.last_seen_at DESC LIMIT ?"
                for r in rows(db, sql, params + [cap]):
                    found.append(item_candidate(r, "always"))
        found.sort(key=lambda c: (-c.last_seen, c.id))
        for c in found[:cap]:
            _merge(out_map, c)

    out = list(out_map.values())
    fill_categories(db, out)
    return out


def fill_categories(db: sqlite3.Connection, cands: list[Candidate]) -> None:
    """Category labels from classification (PK lookup by record_id), max confidence per category."""
    sql = "SELECT category, MAX(confidence) AS conf FROM classification WHERE record_id = ? GROUP BY category"
    cache: dict[int, list] = {}
    for c in cands:
        if c.type == "summary":
            c.cats = [{"category": c.scope_ref, "confidence": 1}] if c.scope == "category" else []
            continue
        if c.record_id is None:
            continue
        v = cache.get(c.record_id)
        if v is None:
            v = sorted(({"category": x["category"], "confidence": x["conf"]} for x in rows(db, sql, [c.record_id])),
                       key=lambda x: -x["confidence"])
            cache[c.record_id] = v
        c.cats = v


# ---------------------------------------------------------------------------------------------
# Ranking (4.5)
# ---------------------------------------------------------------------------------------------
def _load_edges(db: sqlite3.Connection, project_id: int, ids: list[int]) -> list[dict]:
    edges: list[dict] = []
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        ph = marks(len(chunk))
        for r in rows(db, f"""SELECT r.src_id AS a, r.dst_id AS b, r.type AS type, o.status AS st FROM relation r JOIN item o ON o.id = r.dst_id
        WHERE r.project_id = ? AND r.src_type = 'item' AND r.dst_type = 'item' AND r.src_id IN ({ph}) AND o.project_id = r.project_id""",
                      [project_id, *chunk]):
            edges.append({"a": r["a"], "b": r["b"], "type": r["type"], "other_status": r["st"], "dir": "out"})
        for r in rows(db, f"""SELECT r.dst_id AS a, r.src_id AS b, r.type AS type, o.status AS st FROM relation r JOIN item o ON o.id = r.src_id
        WHERE r.project_id = ? AND r.dst_type = 'item' AND r.src_type = 'item' AND r.dst_id IN ({ph}) AND o.project_id = r.project_id""",
                      [project_id, *chunk]):
            edges.append({"a": r["a"], "b": r["b"], "type": r["type"], "other_status": r["st"], "dir": "in"})
    return edges


def rank_candidates(db: sqlite3.Connection, project_id: int, cands: list[Candidate], *, intent: str, cat_weights: dict,
                    query: str | None = None, has_query: bool = False, now: float, cfg: RankingConfig) -> list[Candidate]:
    w = cfg.intent_weights.get(intent) or cfg.weights
    item_ids = [c.id for c in cands if c.type == "item"]
    edges = _load_edges(db, project_id, item_ids) if item_ids else []
    by_item = {c.id: c for c in cands if c.type == "item"}

    neighbours: dict[str, list[tuple[Candidate, float]]] = {}
    for e in edges:
        me = by_item.get(e["a"])
        if me is None:
            continue
        if e["type"] == "supersedes":
            (me.supersedes if e["dir"] == "out" else me.superseded_by).append(e["b"])
        if e["type"] == "conflicts_with" and me.status == "open" and e["other_status"] == "open":
            me.conflicts.append(e["b"])
        other = by_item.get(e["b"])
        rw = cfg.relation_weight.get(e["type"], 0)
        if other is not None and rw > 0:
            neighbours.setdefault(me.key, []).append((other, rw))

    # rel: min-max normalised bm25 per candidate type + category weight
    rng: dict[str, tuple[float, float]] = {}
    for c in cands:
        if c.bm25 is None:
            continue
        r = rng.get(c.type)
        rng[c.type] = (min(r[0], c.bm25), max(r[1], c.bm25)) if r else (c.bm25, c.bm25)
    q = (query or "").lower()
    for c in cands:
        norm = 0.0
        if has_query and c.bm25 is not None:
            lo, hi = rng[c.type]
            norm = 1 if hi == lo else (c.bm25 - lo) / (hi - lo)
        cw = max(cat_weights.get(x["category"], 0) for x in c.cats) if c.cats else cfg.uncategorised_weight
        c.rel = clamp01(0.7 * norm + 0.3 * cw)
        hl = cfg.half_life_days.get("raw" if c.type == "record" else c.kind, cfg.half_life_days["default"])
        age_days = max(0, (now - c.ts) / 864e5)
        c.rec = math.exp((-math.log(2) * age_days) / hl)
        c.auth = clamp01(cfg.tier_weight[c.tier] * (cfg.status_weight.get(c.status, 1) if c.type == "item" else 1) * c.confidence)
        c.dep = 1 if (c.path and q and c.path.lower() in q) else 0
        c.penalty = 0
        c.flags = []
        if c.superseded_by or c.status == "superseded":
            c.penalty += cfg.stale_penalty
            c.flags.append("stale")
        if c.conflicts:
            c.penalty += cfg.conflict_penalty
            c.flags.append("conflict")

    def val(c: Candidate) -> float:
        return w["rel"] * c.rel + w["rec"] * c.rec + w["auth"] * c.auth + w["dep"] * min(1, c.dep) - c.penalty

    # greedy: after each pick, bump dep of neighbours so related items cluster
    remaining = list(cands)
    out: list[Candidate] = []
    while remaining:
        best_i = -1
        bv = -math.inf
        for i, c in enumerate(remaining):
            v = val(c)
            if v > bv or (v == bv and best_i >= 0 and (c.ts > remaining[best_i].ts or (c.ts == remaining[best_i].ts and c.id < remaining[best_i].id))):
                best_i, bv = i, v
        pick = remaining.pop(best_i)
        pick.score = clamp01(bv)
        out.append(pick)
        for to, nw in neighbours.get(pick.key, []):
            if any(x is to for x in remaining):
                to.dep = min(1, to.dep + nw)
    return out


# ---------------------------------------------------------------------------------------------
# route()
# ---------------------------------------------------------------------------------------------
@dataclass
class RouteResult:
    project_id: int
    project: dict
    intent: str
    categories: list
    cat_weights: dict
    candidates: list
    trace: dict


def route(db: sqlite3.Connection, *, project: dict, tool: str, query: str | None = None, budget_tokens: int = 0,
          tiers: list[str], categories: list[str] | None = None, since: float | None = None, until: float | None = None,
          mode: str = "search", now: float, cfg: RankingConfig | None = None, limit: int | None = None) -> RouteResult:
    cfg = cfg or make_config()
    intent = detect_intent(tool, query)
    hard = bool(categories)
    cat_w = {c: 1 for c in categories} if hard else category_weights(intent, cfg)
    cats = list(categories) if hard else select_categories(cat_w, cfg)
    compile_ = mode == "compile"
    q = (query or "").strip() or None
    cands = gather(db, project_id=project["id"], query=q, tiers=tiers, categories=categories if hard else None,
                   selected_cats=cats, since=since, until=until,
                   sources={"fts": True, "recent": compile_, "summaries": compile_, "always": compile_})
    counts: dict[str, int] = {"gathered": len(cands)}
    for c in cands:
        for o in sorted(c.origins):
            counts[o] = counts.get(o, 0) + 1
    ranked = rank_candidates(db, project["id"], cands, intent=intent, cat_weights=cat_w, query=q, has_query=bool(q),
                             now=now, cfg=cfg)
    trace: dict = {}
    if not ranked:
        trace["reason"] = "no_candidates"
    trace.update({"ftsMatch": fts_query(q), "counts": counts, "weights": cfg.intent_weights.get(intent) or cfg.weights,
                  "weightsHash": weights_hash(cfg), "hardCategories": hard})
    return RouteResult(project["id"], project, intent, cats, cat_w, ranked, trace)


def list_items(db: sqlite3.Connection, *, project_id: int, kinds: list[str], statuses: list[str], tiers: list[str],
               categories: list[str] | None = None, since: float | None = None, until: float | None = None,
               since_col: str = "last_seen_at", limit: int, origin: str | None = None) -> list[Candidate]:
    """Index-driven item listing: one query per (kind,status) pair on idx_item_route, newest first."""
    out: dict[str, Candidate] = {}
    for kind in kinds:
        for status in statuses:
            params: list = [project_id, kind, status]
            w = ""
            if tiers:
                w += f" AND i.tier IN ({marks(len(tiers))})"
                params.extend(tiers)
            if since is not None:
                w += f" AND i.{since_col} >= ?"
                params.append(since)
            if until is not None:
                w += " AND i.first_seen_at <= ?"
                params.append(until)
            if categories:
                w += f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = i.primary_record_id AND c.category IN ({marks(len(categories))}))"
                params.extend(categories)
            sql = f"{ITEM_SELECT} WHERE i.project_id = ? AND i.kind = ? AND i.status = ?{w} ORDER BY i.last_seen_at DESC LIMIT ?"
            for r in rows(db, sql, params + [limit]):
                c = item_candidate(r, origin or "list")
                out[c.key] = c
    arr = list(out.values())
    fill_categories(db, arr)
    return arr
