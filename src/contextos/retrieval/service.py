"""The 8 retrieval tools (03-mcp-api 2.x). Synchronous; each takes one args dict and returns a JSON-serialisable dict."""
from __future__ import annotations

import math
import re
import sqlite3
import time
from dataclasses import dataclass
from functools import cmp_to_key
from typing import Any, Callable

from contextos.core.tokens import ESTIMATOR, estimate_tokens

from .compiler import ALL_INCLUDE, DEFAULT_BUDGET, compile as compile_context
from .errors import ContextError
from .items import item_id, src_for, to_item
from .log import write_compile_log
from .router import (ITEM_COLS, ITEM_JOINS, ITEM_SELECT, Candidate, RankingConfig, fill_categories, fts_query, gather,
                     item_candidate, list_items, make_config, rank_candidates, record_candidate, resolve_project, route, row,
                     rows, summary_candidate)
from .util import (CATEGORIES, TIERS, adapter_code, decode_cursor, encode_cursor, jdumps, nbytes, parse_time, round2, sess8,
                   sha256, to_iso)

MAX_TOKENS = 8000
MAX_BYTES = 32 * 1024
DEFAULT_TOKEN_BUDGET = 1500
RETRIEVE_TEXT_CAP = 4000   # retrieve_session is the drill-down tool: longer than the 600-char compact cap

TOOL_METHODS = (
    "search_project_context", "retrieve_session", "get_project_summary", "get_architecture_decisions",
    "get_implementation_history", "get_related_sessions", "get_recent_changes", "compile_agent_context",
)


@dataclass
class _Ctx:
    project: dict
    now: float
    t0: float
    args: dict
    tool: str


def _is_int(v: Any) -> bool:
    return (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and math.isfinite(v) and v == int(v))


def _as_arr(v: Any, allowed: list | tuple, field: str) -> list | None:
    if v is None:
        return None
    if not isinstance(v, list) or any(not isinstance(x, str) or x not in allowed for x in v):
        raise ContextError("INVALID_ARGUMENT", f"invalid {field}", f"{field} must be an array of: {'|'.join(allowed)}")
    return v


def _arr_or(v: Any, allowed: list | tuple, field: str, default: list) -> list:
    r = _as_arr(v, allowed, field)
    return default if r is None else r


def _int_in(v: Any, lo: int, hi: int, default: int, field: str) -> int:
    if v is None:
        return default
    if not _is_int(v) or v < lo or v > hi:
        raise ContextError("INVALID_ARGUMENT", f"{field} must be an integer {lo}..{hi}", field)
    return int(v)


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _dig(v: Any) -> bool:
    return isinstance(v, str) and re.fullmatch(r"\d+", v) is not None


class ContextService:
    """Holds one DB connection + options; exactly 8 public tool methods."""

    def __init__(self, db: sqlite3.Connection, *, allow_projects: list | None = None, bound_project: str | int | None = None,
                 caller: str | None = None, config: dict | RankingConfig | None = None, now: Callable[[], float] | None = None,
                 git_common_dir: Callable[[str], str | None] | None = None) -> None:
        self._db = db
        self._allow = allow_projects
        self._bound = bound_project
        self._caller = caller
        self._cfg = make_config(config)
        self._now = now or (lambda: int(time.time() * 1000))
        self._git = git_common_dir

    # ---- shared plumbing -------------------------------------------------------------------
    def _begin(self, tool: str, args: Any) -> _Ctx:
        if not isinstance(args, dict):
            raise ContextError("INVALID_ARGUMENT", "args must be an object")
        t0 = time.perf_counter()
        kw: dict = {}
        if args.get("project") is not None:
            kw["project_id"] = args["project"]
        if self._bound is not None:
            kw["bound_project"] = self._bound
        if args.get("cwd"):
            kw["cwd"] = args["cwd"]
        if args.get("project_key"):
            kw["project_key"] = args["project_key"]
        if self._allow is not None:
            kw["allow"] = self._allow
        if self._git is not None:
            kw["git_common_dir"] = self._git
        db = self._db
        try:
            project = resolve_project(db, **kw)
        except ContextError as e:
            if e.code == "PROJECT_FORBIDDEN":
                ref = args["project"] if args.get("project") is not None else self._bound
                if ref is not None:
                    s = str(ref)
                    r = row(db, "SELECT id FROM project WHERE id = ? OR project_key = ? OR name = ?",
                            [int(s) if _dig(s) else -1, s, s])
                    if r:
                        try:
                            write_compile_log(db, project_id=r["id"], tool=tool, caller=self._caller, args=args,
                                              status="denied", now=self._now())
                        except sqlite3.Error:
                            pass
            raise
        return _Ctx(project, self._now(), t0, args, tool)

    @staticmethod
    def _budget(a: dict, default: int = DEFAULT_TOKEN_BUDGET) -> int:
        return _int_in(a.get("token_budget"), 100, MAX_TOKENS, default, "token_budget")

    @staticmethod
    def _limit(a: dict, default: int = 10, mx: int = 50) -> int:
        return _int_in(a.get("limit"), 1, mx, default, "limit")

    @staticmethod
    def _cats(a: dict) -> list | None:
        return _as_arr(a.get("categories"), CATEGORIES, "categories")

    @staticmethod
    def _times(a: dict, now: float) -> dict:
        out: dict = {}
        if a.get("since") is not None:
            out["since"] = parse_time(a["since"], now, "since")
        if a.get("until") is not None:
            out["until"] = parse_time(a["until"], now, "until")
        return out

    @staticmethod
    def _hash(ctx: _Ctx, extra: Any) -> str:
        return sha256(jdumps([ctx.project["id"], ctx.tool, extra]))[:8]

    def _pack(self, rows_: list, *, budget: int, offset: int, more: bool, hash: str, key: str = "items",  # noqa: A002
              extra: dict | None = None, warn: list | None = None, total: int | None = None) -> tuple[dict, list]:
        """Pack rows in rank order under min(token_budget, 8000 tokens, 32KB); drop (never cut) the last item."""
        cap = min(budget, MAX_TOKENS)

        def build(n: int, used: int) -> dict:
            r: dict = {"v": "1", **(extra or {}), key: rows_[:n]}
            if n < len(rows_) or more:
                r["next"] = encode_cursor(offset + n, hash)
            if total is not None:
                r["total"] = total
            if n < len(rows_):
                r["trunc"] = True
            r["tok"] = {"used": used, "budget": budget, "est": True, "estimator": ESTIMATOR}
            if warn:
                r["warn"] = warn
            return r

        def fits(n: int) -> bool:
            s = jdumps(build(n, 99999))
            return estimate_tokens(s) <= cap and nbytes(s) <= MAX_BYTES

        n = 0
        while n < len(rows_) and fits(n + 1):
            n += 1
        if n == 0 and rows_:
            need = estimate_tokens(jdumps(build(1, 99999)))
            raise ContextError("BUDGET_TOO_SMALL", "token_budget too small for one item", f"minimum about {need}")
        resp = build(n, 0)
        resp["tok"]["used"] = estimate_tokens(jdumps(resp))
        return resp, rows_[:n]

    def _finish(self, ctx: _Ctx, resp: dict, included: list, budget: int, route_info: Any = None) -> dict:
        nb = nbytes(jdumps(resp))
        try:
            write_compile_log(self._db, project_id=ctx.project["id"], tool=ctx.tool, caller=self._caller, args=ctx.args,
                              **({"route": route_info} if route_info else {}), budget=budget, out_tokens=resp["tok"]["used"],
                              included=included, nbytes=nb, latency_ms=round((time.perf_counter() - ctx.t0) * 1000, 2),
                              status="ok" if included else "empty", now=ctx.now)
        except sqlite3.Error:
            if isinstance(resp.get("warn"), list):
                resp["warn"].append("log_failed")
        return resp

    @staticmethod
    def _inc(cs: list[Candidate]) -> list[dict]:
        return [{"type": c.type, "id": c.id, "tier": c.tier} for c in cs]

    def _session_by_ref(self, project_id: int, ref: str) -> dict:
        cols = ("s.id AS id, s.external_session_id AS ext, s.agent AS agent, s.started_at AS start, "
                "s.last_activity_at AS end, s.record_count AS n, src.adapter AS adapter")
        base = f"SELECT {cols} FROM session s JOIN source src ON src.id = s.source_id WHERE s.project_id = ?"
        db = self._db
        rs = rows(db, f"{base} AND s.external_session_id = ? ORDER BY s.id LIMIT 2", [project_id, ref])
        if not rs and _dig(ref):
            rs = rows(db, f"{base} AND s.id = ?", [project_id, int(ref)])
        if not rs and len(ref) >= 4:
            esc = re.sub(r"[\\%_]", lambda m: "\\" + m.group(0), ref)
            rs = rows(db, f"{base} AND s.external_session_id LIKE ? ESCAPE '\\' ORDER BY s.id LIMIT 2", [project_id, esc + "%"])
            if len(rs) > 1:
                raise ContextError("INVALID_ARGUMENT", "session_id prefix is ambiguous", "use a longer id")
        if not rs:
            raise ContextError("NOT_FOUND", "session not found in project")
        r = rs[0]
        return {"id": r["id"], "ext": str(r["ext"]), "agent": r["agent"], "start": r["start"], "end": r["end"],
                "n": r["n"], "adapter": str(r["adapter"])}

    def _session_cats(self, project_id: int, sid: int) -> list[str]:
        return [r["cat"] for r in rows(self._db, """SELECT c.category AS cat FROM item i JOIN classification c ON c.record_id = i.primary_record_id
       WHERE i.project_id = ? AND i.session_id = ? GROUP BY c.category ORDER BY MAX(c.confidence) DESC LIMIT 3""", [project_id, sid])]

    def _session_summary(self, project_id: int, ext: str, sid: int) -> Candidate | None:
        r = row(self._db, """SELECT m.id AS id, m.scope AS scope, m.scope_ref AS scope_ref, m.body AS body, m.created_at AS created_at FROM summary m
      WHERE m.project_id = ? AND m.scope = 'session' AND m.scope_ref IN (?, ?) AND m.is_current = 1 ORDER BY m.version DESC LIMIT 1""",
                [project_id, ext, str(sid)])
        return summary_candidate({**r, "scope_ref": ext}, "summary") if r else None

    def _index_empty(self, pid: int) -> bool:
        db = self._db
        return (db.execute("SELECT 1 FROM item WHERE project_id = ? LIMIT 1", [pid]).fetchone() is None
                and db.execute("SELECT 1 FROM summary WHERE project_id = ? LIMIT 1", [pid]).fetchone() is None
                and db.execute("SELECT 1 FROM source_record WHERE project_id = ? LIMIT 1", [pid]).fetchone() is None)

    def _rank_list(self, ctx: _Ctx, cands: list[Candidate], intent: str, query: str | None = None) -> list[Candidate]:
        return rank_candidates(self._db, ctx.project["id"], cands, intent=intent,
                               cat_weights=self._cfg.intent_categories.get(intent) or {}, query=query or None,
                               has_query=bool(query), now=ctx.now, cfg=self._cfg)

    @staticmethod
    def _with_graph(c: Candidate, it: dict) -> dict:
        if c.supersedes:
            it["supersedes"] = f"it_{c.supersedes[0]}"
        if c.conflicts:
            it["conflicts"] = [f"it_{x}" for x in c.conflicts]
        return it

    def _with_src(self, items: list[dict], cs: list[Candidate]) -> None:
        for it, c in zip(items, cs):
            s = src_for(self._db, c)
            if s:
                it["src"] = s

    # ---- 2.1 search_project_context --------------------------------------------------------
    def search_project_context(self, args: dict) -> dict:
        ctx = self._begin("search_project_context", args)
        q = args.get("query")
        if not isinstance(q, str) or len(q) < 1 or len(q) > 500:
            raise ContextError("INVALID_ARGUMENT", "query must be 1..500 chars", "query")
        budget = self._budget(args)
        limit = self._limit(args)
        categories = self._cats(args)
        tiers = _arr_or(args.get("tiers"), TIERS, "tiers", ["extracted"])   # generated and raw are opt-in
        tr = self._times(args, ctx.now)
        min_score = args["min_score"] if _num(args.get("min_score")) else 0
        h = self._hash(ctx, [q, categories, tiers, tr, min_score])
        offset = decode_cursor(args.get("cursor"), h)
        r = route(self._db, project=ctx.project, tool=ctx.tool, query=q, budget_tokens=budget, tiers=tiers,
                  categories=categories, mode="search", now=ctx.now, cfg=self._cfg, **tr)
        all_ = [c for c in r.candidates if c.score >= min_score]
        page = all_[offset:offset + limit]
        items = [to_item(c) for c in page]
        self._with_src(items, page)
        warn: list[str] = []
        if any(c.tier == "raw" for c in page):
            warn.append("raw_text_requires_retrieve_session")
        for c in page:
            if "conflict" in c.flags:
                warn.append(f"conflict:{item_id(c)}")
        extra: dict = {}
        if args.get("facets"):
            f: dict[str, int] = {}
            for c in all_:
                for x in c.cats[:3]:
                    f[x["category"]] = f.get(x["category"], 0) + 1
            extra["facets"] = {"cat": f}
        resp, kept = self._pack(items, budget=budget, offset=offset, more=len(all_) > offset + len(page), hash=h,
                                total=len(all_), extra=extra, warn=warn)
        return self._finish(ctx, resp, self._inc(page[:len(kept)]), budget,
                            {"intent": r.intent, "categories": r.categories, "counts": r.trace["counts"]})

    # ---- 2.2 retrieve_session --------------------------------------------------------------
    def retrieve_session(self, args: dict) -> dict:
        ctx = self._begin("retrieve_session", args)
        sid_arg = args.get("session_id")
        if not isinstance(sid_arg, str) or not sid_arg:
            raise ContextError("INVALID_ARGUMENT", "session_id required", "session_id")
        view = args.get("view") or "summary"
        if view not in ("summary", "items", "raw"):
            raise ContextError("INVALID_ARGUMENT", "invalid view", "view")
        budget = self._budget(args)
        limit = self._limit(args)
        categories = self._cats(args)
        s = self._session_by_ref(ctx.project["id"], sid_arg)
        h = self._hash(ctx, [s["id"], view, categories, args.get("around_ref")])
        offset = decode_cursor(args.get("cursor"), h)
        pid = ctx.project["id"]
        db = self._db
        items: list[dict] = []
        included: list[Candidate] = []
        more = False
        warn: list[str] = []

        if view == "summary":
            sm = self._session_summary(pid, s["ext"], s["id"])
            if sm:
                sm.session_ext = s["ext"]
                sm.score = 1
                items = [to_item(sm, max_text=RETRIEVE_TEXT_CAP)]
                self._with_src(items, [sm])
                included = [sm]
            else:
                warn.append("no_generated_summary")
        elif view == "items":
            params: list = [pid, s["id"]]
            w = ""
            if categories:
                w = f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = i.primary_record_id AND c.category IN ({','.join('?' * len(categories))}))"
                params.extend(categories)
            rs = rows(db, f"{ITEM_SELECT} WHERE i.project_id = ? AND i.session_id = ?{w} ORDER BY i.first_seen_at, i.id LIMIT ? OFFSET ?",
                      params + [limit + 1, offset])
            more = len(rs) > limit
            cs = [item_candidate(r, "session") for r in rs[:limit]]
            fill_categories(db, cs)
            for c in cs:
                c.score = c.confidence
            items = [self._with_graph(c, to_item(c, max_text=RETRIEVE_TEXT_CAP, with_path=True)) for c in cs]
            self._with_src(items, cs)
            included = cs
        else:
            params = [pid, s["id"]]
            where = "r.project_id = ? AND r.session_id = ?"
            tail = "ORDER BY r.source_seq, r.id LIMIT ? OFFSET ?"
            tp: list = [limit + 1, offset]
            if args.get("around_ref"):
                around = args["around_ref"]
                m = re.match(r"^(?:cm|cc|gen|x):[^:]*:(.+)\Z", around)
                sref = m.group(1) if m else around
                base = row(db, "SELECT source_seq AS q FROM source_record WHERE project_id = ? AND session_id = ? AND source_ref = ? ORDER BY version DESC LIMIT 1",
                           [pid, s["id"], sref])
                if base is None or base["q"] is None:
                    raise ContextError("NOT_FOUND", "around_ref not found in session")
                k = math.ceil(limit / 2)
                where += " AND r.source_seq BETWEEN ? AND ?"
                params.extend([base["q"] - k, base["q"] + k])
            if categories:
                where += f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = r.id AND c.category IN ({','.join('?' * len(categories))}))"
                params.extend(categories)
            rs = rows(db, f"""SELECT r.id AS id, r.kind AS kind, r.path AS path, r.source_ref AS source_ref, r.occurred_at AS ts, r.body_redacted AS body,
          r.redaction_count AS red, ? AS session_id, ? AS sess_ext, ? AS adapter
        FROM source_record r WHERE {where}
          AND r.version = (SELECT MAX(r2.version) FROM source_record r2 WHERE r2.source_id = r.source_id AND r2.source_ref = r.source_ref)
        {tail}""", [s["id"], s["ext"], s["adapter"], *params, *tp])
            more = len(rs) > limit
            rr = rs[:limit]
            cs = [record_candidate(r, "session") for r in rr]
            fill_categories(db, cs)
            red = 0
            items = []
            for c, r in zip(cs, rr):
                red += int(r["red"])
                c.score = 1
                items.append(to_item(c, text=str(r["body"]), max_text=RETRIEVE_TEXT_CAP, with_path=True))
            if red > 0:
                warn.append(f"redacted:{red}")
            included = cs
        extra: dict = {}
        if offset == 0:
            extra["session"] = {"id": s["ext"], "agent": s["agent"], "start": to_iso(s["start"]) if s["start"] else None,
                                "end": to_iso(s["end"]) if s["end"] else None, "n_records": s["n"],
                                "cats": self._session_cats(pid, s["id"])}
        resp, kept = self._pack(items, budget=budget, offset=offset, more=more, hash=h, extra=extra, warn=warn)
        return self._finish(ctx, resp, self._inc(included[:len(kept)]), budget)

    # ---- 2.3 get_project_summary -----------------------------------------------------------
    def get_project_summary(self, args: dict) -> dict:
        ctx = self._begin("get_project_summary", args)
        budget = self._budget(args, 1500)
        all_secs = ["overview", "stack", "open_issues", "constraints", "status"]
        sections = _arr_or(args.get("sections"), all_secs, "sections", all_secs)
        pid = ctx.project["id"]
        db = self._db
        if self._index_empty(pid):
            raise ContextError("INDEX_NOT_READY", "project has no index yet", "wait for first ingest")
        tiers = ["extracted", "generated"]

        def top(kinds: list[str], statuses: list[str], n: int) -> list[Candidate]:
            cs = list_items(db, project_id=pid, kinds=kinds, statuses=statuses, tiers=tiers, limit=n)
            cs.sort(key=lambda c: (-c.last_seen, c.id))
            return cs[:n]

        def line(cs: list[Candidate]) -> str:
            return "\n".join(f"- {c.title}" for c in cs)

        warn: list[str] = []
        out: list[dict] = []
        ids: list[Candidate] = []
        proj = row(db, """SELECT m.id AS id, m.scope AS scope, m.scope_ref AS scope_ref, m.body AS body, m.created_at AS created_at, m.input_max_record_id AS imr
      FROM summary m WHERE m.project_id = ? AND m.scope = 'project' AND m.scope_ref = '' AND m.is_current = 1""", [pid])
        as_of: float = 0
        stale = False

        def add_extracted(sec: str, cs: list[Candidate]) -> None:
            if cs:
                out.append({"section": sec, "tier": "extracted", "text": line(cs), "src": [item_id(c) for c in cs]})
                ids.extend(cs)

        for sec in sections:
            if sec == "overview":
                if proj:
                    c = summary_candidate(proj, "summary")
                    as_of = max(as_of, c.ts)
                    out.append({"section": sec, "tier": "generated", "text": f"[gen] {c.text}", "src": src_for(db, c)})
                    newest = row(db, "SELECT id FROM source_record WHERE project_id = ? ORDER BY occurred_at DESC LIMIT 1", [pid])
                    if newest and proj["imr"] is not None and proj["imr"] < newest["id"]:
                        stale = True
                else:
                    warn.append("no_generated_summary")
                    add_extracted(sec, top(["decision", "fact"], ["open", "resolved"], 5))
            elif sec == "stack":
                add_extracted(sec, top(["dependency"], ["open", "resolved"], 8))
            elif sec == "open_issues":
                add_extracted(sec, top(["issue"], ["open"], 8))
            elif sec == "constraints":
                add_extracted(sec, top(["constraint"], ["open", "resolved"], 8))
            else:
                sm = row(db, """SELECT m.id AS id, m.scope AS scope, m.scope_ref AS scope_ref, m.body AS body, m.created_at AS created_at
          FROM summary m WHERE m.project_id = ? AND m.scope = 'session' AND m.is_current = 1 ORDER BY m.created_at DESC LIMIT 1""", [pid])
                if sm:
                    c = summary_candidate(sm, "summary")
                    as_of = max(as_of, c.ts)
                    out.append({"section": sec, "tier": "generated", "text": f"[gen] {c.text}", "src": src_for(db, c)})
                else:
                    add_extracted(sec, top(["implementation"], ["open", "resolved"], 5))
        for c in ids:
            as_of = max(as_of, c.updated_at)
        # cap each section text, then pack under budget
        rs = [{**o, "text": o["text"][:1800] + "…" if len(o["text"]) > 600 * 3 else o["text"], "src": o["src"][:5]} for o in out]
        cap = min(budget, MAX_TOKENS)

        def build(n: int, used: int) -> dict:
            r: dict = {"v": "1", "summary": rs[:n], "as_of": to_iso(as_of or ctx.now)}
            if stale:
                r["stale"] = True
            r["tok"] = {"used": used, "budget": budget, "est": True, "estimator": ESTIMATOR}
            w = [*warn, *(["truncated"] if n < len(rs) else [])]
            if w:
                r["warn"] = w
            return r

        n = 0
        while n < len(rs) and estimate_tokens(jdumps(build(n + 1, 99999))) <= cap:
            n += 1
        if n == 0 and rs:
            raise ContextError("BUDGET_TOO_SMALL", "token_budget too small for one section",
                               f"minimum about {estimate_tokens(jdumps(build(1, 99999)))}")
        resp = build(n, 0)
        resp["tok"]["used"] = estimate_tokens(jdumps(resp))
        return self._finish(ctx, resp, self._inc(ids), budget)

    # ---- 2.4 get_architecture_decisions ----------------------------------------------------
    def get_architecture_decisions(self, args: dict) -> dict:
        ctx = self._begin("get_architecture_decisions", args)
        budget = self._budget(args)
        limit = self._limit(args)
        statuses = _arr_or(args.get("status"), ["open", "resolved", "superseded"], "status", ["open", "resolved"])
        tiers = _arr_or(args.get("tiers"), ["extracted", "generated"], "tiers", ["extracted", "generated"])
        tr = self._times(args, ctx.now)
        categories = self._cats(args)
        t = args.get("topic")
        topic = t.strip() if isinstance(t, str) and t.strip() else None
        h = self._hash(ctx, [statuses, tiers, tr, topic, categories])
        offset = decode_cursor(args.get("cursor"), h)
        pid = ctx.project["id"]
        if topic:
            cands = [c for c in gather(self._db, project_id=pid, query=topic, tiers=tiers, kinds=["decision"], statuses=statuses,
                                       categories=categories, sources={"fts": True}, **tr) if c.type == "item"]
        else:
            cands = list_items(self._db, project_id=pid, kinds=["decision"], statuses=statuses, tiers=tiers,
                               categories=categories, limit=200, **tr)
        ranked = self._rank_list(ctx, cands, "design", topic)
        ranked.sort(key=lambda c: (-c.score, -c.ts, c.id))
        page = ranked[offset:offset + limit]
        items = [self._with_graph(c, to_item(c)) for c in page]
        warn = [f"conflict:{item_id(c)}" for c in page if "conflict" in c.flags]
        resp, kept = self._pack(items, budget=budget, offset=offset, more=len(ranked) > offset + len(page), hash=h, warn=warn)
        return self._finish(ctx, resp, self._inc(page[:len(kept)]), budget)

    # ---- 2.5 get_implementation_history ----------------------------------------------------
    def get_implementation_history(self, args: dict) -> dict:
        ctx = self._begin("get_implementation_history", args)
        p = args.get("path")
        path = p if isinstance(p, str) and p else None
        t = args.get("topic")
        topic = t.strip() if isinstance(t, str) and t.strip() else None
        if not path and not topic:
            raise ContextError("INVALID_ARGUMENT", "one of path or topic is required", "path")
        budget = self._budget(args)
        limit = self._limit(args)
        kinds = _arr_or(args.get("kinds"), ["implementation", "issue", "dependency"], "kinds", ["implementation", "issue", "dependency"])
        order = "asc" if args.get("order") == "asc" else "desc"
        tr = self._times(args, ctx.now)
        categories = self._cats(args)
        tiers = ["extracted", "generated"]
        h = self._hash(ctx, [path, topic, kinds, order, tr, categories])
        offset = decode_cursor(args.get("cursor"), h)
        pid = ctx.project["id"]
        db = self._db
        cands: list[Candidate] = []
        if path:
            prefix = path.endswith("/")
            params: list = [pid, pid]
            w = "rr.path >= ? AND rr.path < ?" if prefix else "rr.path = ?"
            params.extend([path, path + "￿"] if prefix else [path])
            w += f" AND i.kind IN ({','.join('?' * len(kinds))}) AND i.tier IN (?,?)"
            params.extend([*kinds, *tiers])
            if "since" in tr:
                w += " AND i.last_seen_at >= ?"
                params.append(tr["since"])
            if "until" in tr:
                w += " AND i.first_seen_at <= ?"
                params.append(tr["until"])
            if categories:
                w += f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = i.primary_record_id AND c.category IN ({','.join('?' * len(categories))}))"
                params.extend(categories)
            sql = f"""SELECT {ITEM_COLS} FROM source_record rr JOIN item_evidence e ON e.record_id = rr.id JOIN item i ON i.id = e.item_id {ITEM_JOINS}
        WHERE rr.project_id = ? AND i.project_id = ? AND {w} LIMIT 500"""
            m: dict[str, Candidate] = {}
            for r in rows(db, sql, params):
                c = item_candidate(r, "path")
                if not prefix and not c.path:
                    c.path = path
                m[c.key] = c
            cands = list(m.values())
            fill_categories(db, cands)
        if topic:
            hits = [c for c in gather(db, project_id=pid, query=topic, tiers=tiers, kinds=kinds, categories=categories,
                                      sources={"fts": True}, **tr) if c.type == "item"]
            if path:
                keys = {x.key for x in hits}
                cands = [c for c in cands if c.key in keys]
                bm = {x.key: x.bm25 for x in hits}
                for c in cands:
                    c.bm25 = bm.get(c.key)
            else:
                cands = hits
        ranked = self._rank_list(ctx, cands, "implement", topic)
        ranked.sort(key=lambda c: (c.ts if order == "asc" else -c.ts, c.id))
        page = ranked[offset:offset + limit]
        items = [to_item(c, with_path=True) for c in page]
        resp, kept = self._pack(items, budget=budget, offset=offset, more=len(ranked) > offset + len(page), hash=h)
        return self._finish(ctx, resp, self._inc(page[:len(kept)]), budget)

    # ---- 2.6 get_related_sessions ----------------------------------------------------------
    def get_related_sessions(self, args: dict) -> dict:
        ctx = self._begin("get_related_sessions", args)
        has_s = isinstance(args.get("session_id"), str) and args["session_id"] != ""
        has_q = isinstance(args.get("query"), str) and args["query"].strip() != ""
        if has_s == has_q:
            raise ContextError("INVALID_ARGUMENT", "exactly one of session_id or query is required", "session_id")
        budget = self._budget(args)
        limit = self._limit(args, 5, 20)
        tr = self._times(args, ctx.now)
        pid = ctx.project["id"]
        db = self._db
        base = self._session_by_ref(pid, args["session_id"]) if has_s else None
        acc: dict[int, dict] = {}

        def slot(sid: int) -> dict:
            a = acc.get(sid)
            if a is None:
                a = acc[sid] = {"paths": [], "rels": [], "fts": 0}
            return a

        fts_text = args["query"].strip() if has_q else ""
        if base:
            paths = [r["path"] for r in rows(db, "SELECT DISTINCT path FROM source_record WHERE project_id = ? AND session_id = ? AND path IS NOT NULL LIMIT 50", [pid, base["id"]])]
            q = "SELECT DISTINCT session_id AS sid FROM source_record WHERE project_id = ? AND path = ? AND session_id IS NOT NULL AND session_id <> ? LIMIT 50"
            for p in paths:
                for r in rows(db, q, [pid, p, base["id"]]):
                    a = slot(r["sid"])
                    if p not in a["paths"]:
                        a["paths"].append(p)
            my_items = rows(db, "SELECT id, title FROM item WHERE project_id = ? AND session_id = ? LIMIT 100", [pid, base["id"]])
            r_out = "SELECT dst_id AS o FROM relation WHERE project_id = ? AND src_type = 'item' AND src_id = ? AND dst_type = 'item' LIMIT 50"
            r_in = "SELECT src_id AS o FROM relation WHERE project_id = ? AND dst_type = 'item' AND dst_id = ? AND src_type = 'item' LIMIT 50"
            for mi in my_items:
                for q2 in (r_out, r_in):
                    for r in rows(db, q2, [pid, mi["id"]]):
                        s = row(db, "SELECT session_id AS sid FROM item WHERE id = ? AND project_id = ?", [r["o"], pid])
                        if s and s["sid"] and s["sid"] != base["id"]:
                            a = slot(s["sid"])
                            tag = f"relation:it_{r['o']}"
                            if tag not in a["rels"]:
                                a["rels"].append(tag)
            sm = self._session_summary(pid, base["ext"], base["id"])
            fts_text = sm.text if sm else " ".join(m["title"] for m in my_items[:5])
        match = fts_query(fts_text)
        if match:
            rs = rows(db, """SELECT i.session_id AS sid, bm25(item_fts) AS b FROM item_fts JOIN item i ON i.id = item_fts.rowid
        WHERE item_fts MATCH ? AND i.project_id = ? AND i.session_id IS NOT NULL ORDER BY b LIMIT 100""", [match, pid])
            if rs:
                best = -min(r["b"] for r in rs)
                worst = -max(r["b"] for r in rs)
                for r in rs:
                    if base and r["sid"] == base["id"]:
                        continue
                    norm = 1 if best == worst else (-r["b"] - worst) / (best - worst)
                    a = slot(r["sid"])
                    a["fts"] = min(1, a["fts"] + max(0.2, norm) * 0.5)
        ids = list(acc.keys())
        meta: dict[int, dict] = {}
        for i in range(0, len(ids), 200):
            ch = ids[i:i + 200]
            for r in rows(db, f"""SELECT s.id AS id, s.external_session_id AS ext, s.agent AS agent, s.last_activity_at AS e, s.started_at AS st, s.record_count AS n, s.git_branch AS br, src.adapter AS adapter
        FROM session s JOIN source src ON src.id = s.source_id WHERE s.project_id = ? AND s.id IN ({','.join('?' * len(ch))})""", [pid, *ch]):
                meta[r["id"]] = {"ext": str(r["ext"]), "agent": r["agent"], "end": r["e"] if r["e"] is not None else r["st"],
                                 "start": r["st"], "n": r["n"], "adapter": str(r["adapter"]), "branch": r["br"]}
        cand_rows = []
        for sid, a in acc.items():
            m = meta.get(sid)
            if m is None:
                continue
            score = (min(1, min(1, len(a["paths"]) / 3) * 0.4 + min(1, len(a["rels"]) / 2) * 0.3 + a["fts"] * 0.3) if has_s
                     else min(1, a["fts"]))
            why = [*[f"shared_path:{p}" for p in a["paths"][:2]], *a["rels"][:1], *(["fts"] if a["fts"] > 0 else [])][:3]
            cand_rows.append({"sid": sid, "m": m, "score": score, "why": why})
        cand_rows = [r for r in cand_rows
                     if ("since" not in tr or (r["m"]["end"] or 0) >= tr["since"])
                     and ("until" not in tr or (r["m"]["start"] or r["m"]["end"] or 0) <= tr["until"])]
        cand_rows.sort(key=lambda r: (-r["score"], -(r["m"]["end"] or 0), r["sid"]))
        sessions = []
        for r in cand_rows[:limit]:
            m = r["m"]
            sm = self._session_summary(pid, m["ext"], r["sid"])
            text = (f"[gen] {sm.text}" if sm else
                    f"session {sess8(m['ext'])} ({m['agent'] or 'agent'}, {m['n']} records{', ' + m['branch'] if m['branch'] else ''})")
            sessions.append({"id": m["ext"], "score": round2(r["score"]), "ref": f"{adapter_code(m['adapter'])}:{sess8(m['ext'])}:start",
                             "ts": to_iso(m["end"]) if m["end"] else "", "cat": self._session_cats(pid, r["sid"]), "why": r["why"],
                             "text": text[:590] + "…" if len(text) > 600 else text})
        resp, _ = self._pack(sessions, key="sessions", budget=budget, offset=0, more=False, hash=self._hash(ctx, "rel"))
        resp.pop("next", None)
        return self._finish(ctx, resp, [], budget)

    # ---- 2.7 get_recent_changes ------------------------------------------------------------
    def get_recent_changes(self, args: dict) -> dict:
        ctx = self._begin("get_recent_changes", args)
        if args.get("since") is None:
            raise ContextError("INVALID_ARGUMENT", "since is required", "since")
        since = parse_time(args["since"], ctx.now, "since")
        budget = self._budget(args)
        limit = self._limit(args)
        all_kinds = ["decision", "issue", "implementation", "dependency", "constraint", "fact"]
        kinds = _arr_or(args.get("kinds"), all_kinds, "kinds", all_kinds)
        categories = self._cats(args)
        group_by = args.get("group_by") or "kind"
        if group_by not in ("none", "session", "kind"):
            raise ContextError("INVALID_ARGUMENT", "invalid group_by", "group_by")
        until = parse_time(args["until"], ctx.now, "until") if args.get("until") is not None else None
        h = self._hash(ctx, [since, kinds, categories, group_by, until])
        offset = decode_cursor(args.get("cursor"), h)
        pid = ctx.project["id"]
        params: list = [pid, since]
        w = f"i.updated_at >= ? AND i.kind IN ({','.join('?' * len(kinds))}) AND i.tier IN ('extracted','generated')"
        params.extend(kinds)
        if until is not None:
            w += " AND i.updated_at <= ?"
            params.append(until)
        if categories:
            w += f" AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = i.primary_record_id AND c.category IN ({','.join('?' * len(categories))}))"
            params.extend(categories)
        rs = rows(self._db, f"{ITEM_SELECT} WHERE i.project_id = ? AND {w} ORDER BY i.updated_at DESC, i.id LIMIT 500", params)
        cands = [item_candidate(r, "recent") for r in rs]
        fill_categories(self._db, cands)
        ranked = self._rank_list(ctx, cands, "implement")

        def gkey(c: Candidate) -> str:
            return c.kind if group_by == "kind" else (sess8(c.session_ext) if c.session_ext else "-") if group_by == "session" else ""

        korder = {k: i for i, k in enumerate(all_kinds)}

        def cmp(a: Candidate, b: Candidate) -> float:
            if group_by == "kind" and a.kind != b.kind:
                return korder.get(a.kind, 9) - korder.get(b.kind, 9)
            if group_by == "session" and gkey(a) != gkey(b):
                return -1 if gkey(a) < gkey(b) else 1
            return (b.updated_at - a.updated_at) or (a.id - b.id)

        ranked.sort(key=cmp_to_key(cmp))
        page = ranked[offset:offset + limit]
        items = []
        for c in page:
            it = to_item(c, with_path=True)
            if group_by != "none":
                it["g"] = gkey(c)
            items.append(it)
        resp, kept = self._pack(items, budget=budget, offset=offset, more=len(ranked) > offset + len(page), hash=h,
                                extra={"since_resolved": to_iso(since)})
        return self._finish(ctx, resp, self._inc(page[:len(kept)]), budget)

    # ---- 2.8 compile_agent_context ---------------------------------------------------------
    def compile_agent_context(self, args: dict) -> dict:
        ctx = self._begin("compile_agent_context", args)
        task = args.get("task")
        if not isinstance(task, str) or len(task) < 1 or len(task) > 1000:
            raise ContextError("INVALID_ARGUMENT", "task must be 1..1000 chars", "task")
        raw_budget = args.get("token_budget")
        if raw_budget is None:
            raw_budget = DEFAULT_BUDGET
        if not _is_int(raw_budget) or raw_budget > MAX_TOKENS or raw_budget < 1:
            raise ContextError("INVALID_ARGUMENT", "token_budget must be an integer 500..8000", "token_budget")
        raw_budget = int(raw_budget)
        if raw_budget < 500:
            raise ContextError("BUDGET_TOO_SMALL", "token_budget below minimum", "minimum 500")
        include = _arr_or(args.get("include"), ALL_INCLUDE, "include", ALL_INCLUDE)
        fmt = args.get("format") or "markdown"
        if fmt not in ("markdown", "structured"):
            raise ContextError("INVALID_ARGUMENT", "invalid format", "format")
        mt = args.get("min_tier")
        if mt is not None and mt not in ("extracted", "generated"):
            raise ContextError("INVALID_ARGUMENT", "invalid min_tier", "min_tier")
        tiers = ["extracted"] if mt == "extracted" else ["extracted", "generated"]
        categories = self._cats(args)
        tr = self._times(args, ctx.now)
        r = route(self._db, project=ctx.project, tool=ctx.tool, query=task, budget_tokens=raw_budget, tiers=tiers,
                  categories=categories, mode="compile", now=ctx.now, cfg=self._cfg, **tr)
        extra = ["index_not_ready"] if not r.candidates and self._index_empty(ctx.project["id"]) else None
        res = compile_context(self._db, r, budget_tokens=raw_budget, format=fmt, now=ctx.now, include=include, args=args,
                              caller=self._caller, task_cats=r.categories, extra_warn=extra)
        return res.response


def create_service(db: sqlite3.Connection, *, allow_projects: list | None = None, bound_project: str | int | None = None,
                   caller: str | None = None, config: dict | RankingConfig | None = None,
                   now: Callable[[], float] | None = None, git_common_dir: Callable[[str], str | None] | None = None) -> ContextService:
    return ContextService(db, allow_projects=allow_projects, bound_project=bound_project, caller=caller, config=config,
                          now=now, git_common_dir=git_common_dir)
