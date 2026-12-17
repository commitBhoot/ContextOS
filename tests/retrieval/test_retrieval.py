from __future__ import annotations

import hashlib
import json
import re

import pytest

from contextos.core import estimate_tokens
from contextos.retrieval import (ContextError, compile as compile_context, create_service, detect_intent, make_config,
                                 resolve_project, route)
from contextos.retrieval.router import ITEM_FTS_SELECT, ITEM_SELECT
from retrieval_fixtures import NOW, seed

TOOLS = ["compile_agent_context", "get_architecture_decisions", "get_implementation_history", "get_project_summary",
         "get_recent_changes", "get_related_sessions", "retrieve_session", "search_project_context"]


def mk(s=None, **o):
    s = s or seed()
    return s, create_service(s.db, now=lambda: NOW, **o)


def size(o) -> int:
    return estimate_tokens(json.dumps(o, separators=(",", ":"), ensure_ascii=False))


def code_of(fn, *a, **k) -> str:
    with pytest.raises(ContextError) as ei:
        fn(*a, **k)
    return ei.value.code


def test_service_exposes_exactly_the_8_tools():
    _, svc = mk()
    assert sorted(n for n in dir(svc) if not n.startswith("_")) == TOOLS


def test_project_resolution_explicit_git_cwd_key_never_all():
    s = seed()
    db, A, B = s.db, s.A, s.B
    nogit = lambda cwd: None  # noqa: E731
    assert resolve_project(db, project_id="alpha")["id"] == A
    assert resolve_project(db, project_id=B)["id"] == B
    assert resolve_project(db, cwd="/x", git_common_dir=nogit, project_key="bbbbbbbbbbbbbbbb")["id"] == B
    assert resolve_project(db, cwd="C:\\work\\alpha\\src\\deep", git_common_dir=nogit)["id"] == A
    assert resolve_project(db, cwd="C:/work/alpha", git_common_dir=nogit)["id"] == A
    assert code_of(resolve_project, db, cwd="C:/work/alphabet", git_common_dir=nogit) == "UNKNOWN_PROJECT"
    assert code_of(resolve_project, db) == "UNKNOWN_PROJECT"
    assert code_of(resolve_project, db, project_id="nope") == "PROJECT_NOT_FOUND"
    # git common dir -> sha256(dir)[0:16] key
    key = hashlib.sha256(b"/repo/.git").hexdigest()[:16]
    db.execute("UPDATE project SET project_key = ? WHERE id = ?", [key, A])
    assert resolve_project(db, cwd="/elsewhere", git_common_dir=lambda c: "/repo/.git")["id"] == A


def test_intent_detection_and_category_routing():
    assert detect_intent("search_project_context", "why does this throw an error") == "debug"
    assert detect_intent("search_project_context", "should we use postgres or sqlite") == "design"
    assert detect_intent("compile_agent_context", "") == "resume"
    assert detect_intent("compile_agent_context", "continue where we left off") == "resume"
    assert detect_intent("get_architecture_decisions", "whatever") == "design"
    assert detect_intent("get_recent_changes") == "implement"
    assert detect_intent("search_project_context", "add purge detection to src/x.ts") == "implement"
    assert detect_intent("search_project_context", "banana") == "general"
    s, _ = mk()
    p = dict(s.db.execute("SELECT id, project_key, name, root_path FROM project WHERE id = ?", [s.A]).fetchone())
    r = route(s.db, project=p, tool="search_project_context", query="sqlite error", budget_tokens=1000,
              tiers=["extracted"], mode="search", now=NOW)
    assert r.intent == "debug"
    assert r.categories == ["debugging", "testing", "development", "decisions"]


def test_ranking_weights_validated_and_configurable():
    with pytest.raises(ContextError):
        make_config({"weights": {"rel": 0.5, "rec": 0.5, "auth": 0.5, "dep": 0.5}})
    assert make_config().weights == {"rel": 0.40, "rec": 0.25, "auth": 0.20, "dep": 0.15}
    _, svc = mk(config={"weights": {"rel": 1, "rec": 0, "auth": 0, "dep": 0}})
    assert svc
    assert make_config({"halfLifeDays": {"issue": 3}}).half_life_days["issue"] == 3


def test_search_ranked_extracted_default_generated_raw_opt_in_text_cap():
    _, svc = mk()
    r = svc.search_project_context({"project": "alpha", "query": "sqlite fts5 database server"})
    assert r["v"] == "1"
    assert len(r["items"]) >= 1
    assert all(i["tier"] == "extracted" for i in r["items"]), "generated and raw excluded by default"
    assert all(len(i["text"]) <= 600 for i in r["items"])
    assert r["items"][0]["score"] >= r["items"][-1]["score"]
    assert r["tok"]["est"] is True
    assert re.match(r"^cm:8f2a0000:events:\d+$", r["items"][0]["ref"])
    g = svc.search_project_context({"project": "alpha", "query": "sqlite storage", "tiers": ["extracted", "generated"]})
    assert any(i["tier"] == "generated" and i["text"].startswith("[gen]") for i in g["items"])
    raw = svc.search_project_context({"project": "alpha", "query": "sqlite fts5", "tiers": ["raw"]})
    assert raw["items"] and all(i["tier"] == "raw" and not re.search(r"we decided", i["text"]) for i in raw["items"]), \
        "raw bodies are not returned by search"
    assert "raw_text_requires_retrieve_session" in raw["warn"]
    f = svc.search_project_context({"project": "alpha", "query": "sqlite", "facets": True, "categories": ["decisions"]})
    assert f["facets"]
    assert all("decisions" in i["cat"] for i in f["items"])


def test_search_pagination_cursor_and_budget_error():
    _, svc = mk()
    q = "sqlite fts5 adapter schema user_version raw"
    p1 = svc.search_project_context({"project": "alpha", "query": q, "limit": 2})
    assert len(p1["items"]) == 2
    assert p1["next"]
    p2 = svc.search_project_context({"project": "alpha", "query": q, "limit": 2, "cursor": p1["next"]})
    assert all(i["id"] not in [j["id"] for j in p1["items"]] for i in p2["items"])
    assert code_of(svc.search_project_context, {"project": "alpha", "query": q, "limit": 2, "cursor": p1["next"], "categories": ["testing"]}) == "CURSOR_EXPIRED"
    assert code_of(svc.search_project_context, {"project": "alpha", "query": "sqlite", "token_budget": 100}) == "BUDGET_TOO_SMALL"
    assert code_of(svc.search_project_context, {"project": "alpha", "query": ""}) == "INVALID_ARGUMENT"
    assert code_of(svc.search_project_context, {"project": "alpha", "query": "x", "limit": 51}) == "INVALID_ARGUMENT"


def test_response_never_exceeds_token_budget_for_any_tool():
    _, svc = mk()
    for budget in (150, 300, 700):
        try:
            r = svc.search_project_context({"project": "alpha", "query": "sqlite fts5 adapter schema raw", "token_budget": budget})
        except ContextError as e:
            assert e.code == "BUDGET_TOO_SMALL"
            continue
        assert size(r) <= budget, f"search {budget}: {size(r)}"
        assert r["tok"]["used"] <= budget


def test_authorization_isolation_between_two_projects():
    s = seed()
    svc = create_service(s.db, now=lambda: NOW, allow_projects=["alpha"])
    r = svc.search_project_context({"project": "alpha", "query": "SECRETWORD_BETA", "tiers": ["extracted", "generated", "raw"]})
    assert len(r["items"]) == 0
    c = svc.compile_agent_context({"project": "alpha", "task": "SECRETWORD_BETA sqlite decision", "token_budget": 2000, "format": "structured"})
    dumped = json.dumps(c)
    assert "SECRETWORD_BETA" not in dumped and "Beta" not in dumped
    assert code_of(svc.search_project_context, {"project": "beta", "query": "sqlite"}) == "PROJECT_FORBIDDEN"
    assert code_of(svc.search_project_context, {"project": s.B, "query": "sqlite"}) == "PROJECT_FORBIDDEN"
    denied = s.db.execute("SELECT COUNT(*) AS n FROM compile_log WHERE project_id = ? AND status = 'denied'", [s.B]).fetchone()
    assert denied["n"] == 2
    assert code_of(svc.retrieve_session, {"project": "alpha", "session_id": "77770000cccc"}) == "NOT_FOUND"
    assert code_of(svc.retrieve_session, {"project": "alpha", "session_id": str(s.sB)}) == "NOT_FOUND"
    svc_all = create_service(s.db, now=lambda: NOW)
    rb = svc_all.search_project_context({"project": "beta", "query": "SECRETWORD_BETA"})
    assert len(rb["items"]) > 0
    assert all(not re.search(r"Raw records are never|SQLite with FTS5", i["text"]) for i in rb["items"])
    assert code_of(svc_all.search_project_context, {"query": "sqlite"}) == "UNKNOWN_PROJECT"


def test_retrieve_session_summary_items_raw_around_ref():
    _, svc = mk()
    sm = svc.retrieve_session({"project": "alpha", "session_id": "8f2a0000aaaa"})
    assert sm["session"]["id"] == "8f2a0000aaaa"
    assert sm["items"][0]["tier"] == "generated"
    assert sm["items"][0]["text"].startswith("[gen]")
    it = svc.retrieve_session({"project": "alpha", "session_id": "8f2a", "view": "items", "limit": 3})
    assert len(it["items"]) == 3
    assert it["next"]
    raw = svc.retrieve_session({"project": "alpha", "session_id": "8f2a0000aaaa", "view": "raw"})
    assert all(i["tier"] == "raw" for i in raw["items"])
    assert any(re.search(r"we decided sqlite", i["text"]) for i in raw["items"])
    around = svc.retrieve_session({"project": "alpha", "session_id": "8f2a0000aaaa", "view": "raw", "around_ref": "cm:8f2a0000:events:2", "limit": 2})
    assert 1 <= len(around["items"]) <= 2
    assert code_of(svc.retrieve_session, {"project": "alpha", "session_id": "zzzz9999"}) == "NOT_FOUND"


def test_summary_decisions_history_related_recent():
    s, svc = mk()
    ps = svc.get_project_summary({"project": "alpha"})
    assert any(x["section"] == "overview" and x["tier"] == "generated" and x["text"].startswith("[gen]") for x in ps["summary"])
    assert any(x["section"] == "open_issues" for x in ps["summary"])
    assert ps["as_of"]
    e = seed()
    e.db.execute("INSERT INTO project(project_key,name,created_at) VALUES ('cccccccccccccccc','empty',1)")
    assert code_of(create_service(e.db, now=lambda: NOW).get_project_summary, {"project": "empty"}) == "INDEX_NOT_READY"

    d = svc.get_architecture_decisions({"project": "alpha"})
    assert all(i["kind"] == "decision" and i["status"] != "superseded" for i in d["items"])
    dn = next(i for i in d["items"] if i["id"] == f"it_{s.ids['dec1']}")
    assert dn["supersedes"] == f"it_{s.ids['decOld']}"
    d2 = next(i for i in d["items"] if i["id"] == f"it_{s.ids['dec2']}")
    assert f"it_{s.ids['con1']}" in d2["conflicts"]
    dsup = svc.get_architecture_decisions({"project": "alpha", "status": ["superseded"]})
    assert [i["id"] for i in dsup["items"]] == [f"it_{s.ids['decOld']}"]
    dt = svc.get_architecture_decisions({"project": "alpha", "topic": "postgres", "status": ["superseded", "open"]})
    assert dt["items"][0]["id"] == f"it_{s.ids['decOld']}"

    path = "src/ingest/cm-adapter.ts"
    h = svc.get_implementation_history({"project": "alpha", "path": path})
    assert len(h["items"]) >= 2 and all(i["p"] == path for i in h["items"])
    assert h["items"][0]["ts"] >= h["items"][1]["ts"]
    ha = svc.get_implementation_history({"project": "alpha", "path": path, "order": "asc"})
    assert ha["items"][0]["ts"] <= ha["items"][1]["ts"]
    assert code_of(svc.get_implementation_history, {"project": "alpha"}) == "INVALID_ARGUMENT"

    rel = svc.get_related_sessions({"project": "alpha", "session_id": "8f2a0000aaaa"})
    assert isinstance(rel["sessions"], list)
    assert code_of(svc.get_related_sessions, {"project": "alpha"}) == "INVALID_ARGUMENT"
    assert code_of(svc.get_related_sessions, {"project": "alpha", "session_id": "x" * 8, "query": "a"}) == "INVALID_ARGUMENT"
    relq = svc.get_related_sessions({"project": "alpha", "query": "user_version schema adapter"})
    assert len(relq["sessions"]) >= 1 and "fts" in relq["sessions"][0]["why"]

    rc = svc.get_recent_changes({"project": "alpha", "since": "3d"})
    assert len(rc["items"]) > 0 and rc["since_resolved"]
    assert all(re.match(r"^\d{4}-", i["ts"]) and isinstance(i["g"], str) for i in rc["items"])
    assert code_of(svc.get_recent_changes, {"project": "alpha", "since": "yesterday-ish"}) == "INVALID_ARGUMENT"
    rk = svc.get_recent_changes({"project": "alpha", "since": "30d", "kinds": ["issue"]})
    assert all(i["kind"] == "issue" for i in rk["items"])


def test_compile_budget_six_sections_tiers_refs_dedup():
    _, svc = mk()
    task = "add purge detection to the adapter using sqlite fts5 and user_version"
    for budget in (500, 800, 1200, 2000, 4000, 8000):
        for fmt in ("markdown", "structured"):
            r = svc.compile_agent_context({"project": "alpha", "task": task, "token_budget": budget, "format": fmt})
            assert size(r) <= budget, f"{fmt} {budget}: {size(r)}"
            assert r["tok"]["used"] <= budget and r["tok"]["estimator"] == "chars35"
            assert re.match(r"^cl_\d+$", r["log_id"])
    r = svc.compile_agent_context({"project": "alpha", "task": task, "token_budget": 4000})
    md = r["md"]
    assert md.startswith("# ContextOS context: alpha")
    assert "## Constraints and active decisions" in md
    assert re.search(r"\[ctx:aaaaaaaa/8f2a0000#i:\d+@\d{4}-\d\d-\d\d extracted\]", md)
    assert re.search(r"\(generated\) .*\[ctx:[^\]]* generated\]", md)
    assert "we decided sqlite" not in md, "no raw text in compiled context"
    # near-duplicate decisions collapse; superseded decision only appears as a warning
    assert len([ln for ln in md.split("\n") if "Use SQLite with FTS5" in ln]) == 1
    assert re.search(r"stale: it_\d+ (superseded|marked)", md)
    st = svc.compile_agent_context({"project": "alpha", "task": "sqlite storage decision", "token_budget": 3000, "format": "structured", "include": ["decisions"]})
    all_ = [i for x in st["sections"] for i in x["items"]]
    assert len({i["id"] for i in all_}) == len(all_), "items appear once"
    assert all(i["tier"] in ("extracted", "generated") for i in all_)
    assert not any(x["name"] == "history" for x in st["sections"])
    me = svc.compile_agent_context({"project": "alpha", "task": "sqlite storage decision", "token_budget": 3000, "format": "structured", "min_tier": "extracted"})
    assert all(i["tier"] == "extracted" or i["id"].startswith("pj_") for x in me["sections"] for i in x["items"])
    assert code_of(svc.compile_agent_context, {"project": "alpha", "task": "x", "token_budget": 200}) == "BUDGET_TOO_SMALL"
    assert code_of(svc.compile_agent_context, {"project": "alpha", "task": "x", "token_budget": 9000}) == "INVALID_ARGUMENT"


def test_dedup_summary_covered_exact_near_counted():
    s, _ = mk()
    p = dict(s.db.execute("SELECT id, project_key, name, root_path FROM project WHERE id = ?", [s.A]).fetchone())
    r = route(s.db, project=p, tool="compile_agent_context", query="sqlite fts5 decision raw never modified", budget_tokens=4000,
              tiers=["extracted", "generated"], mode="compile", now=NOW)
    res = compile_context(s.db, r, budget_tokens=4000, now=NOW)
    assert res.dedup["coveredSummaries"] == 1, "summary derived from already included items is dropped"
    assert res.dedup["near"] + res.dedup["exact"] >= 1, "near-duplicate decision collapsed"
    entries = [e for x in res.sections for e in x["entries"]]
    assert not any(e.cand is not None and e.cand.type == "summary" and e.cand.id == s.ids["sumCovered"] for e in entries)


def test_compile_log_written_for_every_call_only_write():
    s, svc = mk()
    tables = ["source_record", "item", "summary", "classification", "relation", "session"]
    before = lambda: [s.db.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"] for t in tables]  # noqa: E731
    snap = before()
    r = svc.compile_agent_context({"project": "alpha", "task": "sqlite", "token_budget": 1000})
    svc.search_project_context({"project": "alpha", "query": "sqlite"})
    svc.get_recent_changes({"project": "alpha", "since": "30d"})
    rows = [dict(x) for x in s.db.execute("SELECT * FROM compile_log ORDER BY id").fetchall()]
    assert len(rows) == 3
    assert [x["tool"] for x in rows] == ["compile_agent_context", "search_project_context", "get_recent_changes"]
    for row in rows:
        assert row["estimator"] == "chars35" and row["output_tokens_est"] > 0
        assert row["project_id"] == s.A and row["status"] == "ok"
    assert rows[0]["output_tokens_est"] == r["tok"]["used"]
    assert f"cl_{rows[0]['id']}" == r["log_id"]
    assert rows[0]["budget_tokens"] == 1000
    assert all(x["tier"] != "raw" for x in json.loads(rows[0]["included"]))
    assert before() == snap


def test_explain_query_plan_no_full_scans():
    s, _ = mk()

    def plan(sql, *p):
        return [r["detail"] for r in s.db.execute(f"EXPLAIN QUERY PLAN {sql}", list(p)).fetchall()]

    def no_scan(name, rows):
        for d in rows:
            if re.match(r"^SCAN (\w+)(.*)$", d):
                assert re.search(r"VIRTUAL TABLE INDEX", d), f"{name}: full scan -> {d}\n" + "\n".join(rows)

    M = '"sqlite"'
    no_scan("item fts", plan(f"{ITEM_FTS_SELECT} WHERE item_fts MATCH ? AND i.project_id = ? AND i.tier IN (?) ORDER BY b LIMIT 10", M, s.A, "extracted"))
    no_scan("item fts + cat", plan(f"{ITEM_FTS_SELECT} WHERE item_fts MATCH ? AND i.project_id = ? AND EXISTS (SELECT 1 FROM classification c WHERE c.record_id = i.primary_record_id AND c.category IN (?)) ORDER BY b LIMIT 10", M, s.A, "decisions"))
    no_scan("summary fts", plan("SELECT m.id, bm25(summary_fts) AS b FROM summary_fts JOIN summary m ON m.id = summary_fts.rowid WHERE summary_fts MATCH ? AND m.project_id = ? AND m.is_current = 1 ORDER BY b LIMIT 10", M, s.A))
    no_scan("record fts", plan("SELECT r.id, bm25(record_fts) AS b FROM record_fts JOIN source_record r ON r.id = record_fts.rowid WHERE record_fts MATCH ? AND r.project_id = ? ORDER BY b LIMIT 10", M, s.A))
    recent = plan(f"{ITEM_SELECT} WHERE i.project_id = ? AND i.status = 'open' ORDER BY i.updated_at DESC LIMIT 10", s.A)
    no_scan("recent", recent)
    assert any("idx_item_recent" in d for d in recent), "\n".join(recent)
    route_ = plan(f"{ITEM_SELECT} WHERE i.project_id = ? AND i.kind = ? AND i.status = ? ORDER BY i.last_seen_at DESC LIMIT 10", s.A, "decision", "open")
    no_scan("idx_item_route", route_)
    assert any("idx_item_route" in d for d in route_)
    assert not any("TEMP B-TREE" in d for d in route_), "no temp sort: " + "\n".join(route_)
    no_scan("session items", plan(f"{ITEM_SELECT} WHERE i.project_id = ? AND i.session_id = ? ORDER BY i.first_seen_at LIMIT 10", s.A, s.sA))
    no_scan("raw by session", plan("SELECT r.id FROM source_record r WHERE r.project_id = ? AND r.session_id = ? ORDER BY r.source_seq LIMIT 10", s.A, s.sA))
    no_scan("path history", plan("SELECT i.id FROM source_record rr JOIN item_evidence e ON e.record_id = rr.id JOIN item i ON i.id = e.item_id WHERE rr.project_id = ? AND i.project_id = ? AND rr.path = ?", s.A, s.A, "x"))
    no_scan("summary current", plan("SELECT m.id FROM summary m WHERE m.project_id = ? AND m.scope = 'project' AND m.is_current = 1", s.A))
    no_scan("classification", plan("SELECT category FROM classification WHERE record_id = ?", 1))
    no_scan("relation out", plan("SELECT r.src_id FROM relation r JOIN item o ON o.id = r.dst_id WHERE r.project_id = ? AND r.src_type = 'item' AND r.dst_type = 'item' AND r.src_id IN (1,2)", s.A))
    no_scan("relation in", plan("SELECT r.src_id FROM relation r JOIN item o ON o.id = r.src_id WHERE r.project_id = ? AND r.dst_type = 'item' AND r.src_type = 'item' AND r.dst_id IN (1,2)", s.A))
    no_scan("compile_log", plan("SELECT id FROM compile_log WHERE project_id = ? ORDER BY created_at DESC LIMIT 1", s.A))
