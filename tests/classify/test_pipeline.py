from contextos.classify import (CLASSIFIER_VERSION, classify_pending, decision_facts, detect_supersession,
                                revert_relation)
from helpers import add_record, count, seed

TABLES = ["classification", "item", "item_evidence", "summary", "summary_input", "relation"]


def snapshot(db):
    return ",".join(str(count(db, f"SELECT COUNT(*) n FROM {t}")) for t in TABLES)


def test_classifies_pending_idempotent_incremental():
    ctx = seed()
    add_record(ctx, "toolerr", "TypeError: x is undefined", tool="Bash")
    add_record(ctx, "prompt", "hello there")
    s1 = classify_pending(ctx.db, now=5)
    assert s1.records == 2
    assert count(ctx.db, "SELECT COUNT(*) n FROM source_record r WHERE NOT EXISTS (SELECT 1 FROM classification c "
                         "WHERE c.record_id=r.id AND c.classifier_version=?)", CLASSIFIER_VERSION) == 0
    before = snapshot(ctx.db)
    s2 = classify_pending(ctx.db, now=6)
    assert s2.records == 0
    assert snapshot(ctx.db) == before
    add_record(ctx, "cmd", "npm test", tool="Bash")
    assert classify_pending(ctx.db).records == 1


def test_authority_tiers():
    ctx = seed()
    r = add_record(ctx, "decision", "Q: Which database? -> A: SQLite")
    add_record(ctx, "toolerr", "ENOENT: no such file", tool="Bash")
    classify_pending(ctx.db)
    db = ctx.db
    assert count(db, "SELECT COUNT(*) n FROM classification WHERE NOT (classifier='rules' AND tier='extracted' AND rule_id IS NOT NULL)") == 0
    assert count(db, "SELECT COUNT(*) n FROM item WHERE tier<>'extracted' OR rule_id IS NULL OR primary_record_id IS NULL") == 0
    assert count(db, "SELECT COUNT(*) n FROM item i WHERE NOT EXISTS (SELECT 1 FROM item_evidence e WHERE e.item_id=i.id AND e.role='primary')") == 0
    d = db.execute("SELECT * FROM item WHERE kind='decision'").fetchone()
    assert d["primary_record_id"] == r
    assert d["rule_id"] == "ext.decision.qa"
    assert "Which database? -> SQLite" in d["title"]
    s = db.execute("SELECT * FROM summary").fetchone()
    assert s["tier"] == "generated"
    assert s["generator"] == "extractive-v1"
    assert count(db, "SELECT COUNT(*) n FROM summary_input WHERE summary_id=? AND input_type='record'", s["id"]) >= 1
    assert "Decisions (1)" in s["body"]


def test_fixed_resolves_same_session_issue_only():
    ctx = seed()
    add_record(ctx, "toolerr", "ENOENT: cursor file missing", tool="Bash", at=1000)
    add_record(ctx, "toolerr", "ENOENT: other session", tool="Bash", session=1, at=1100)
    fix = add_record(ctx, "assistant", "Fixed the missing cursor file handling.", at=2000)
    classify_pending(ctx.db)
    issues = ctx.db.execute("SELECT title,status FROM item WHERE kind='issue' ORDER BY id").fetchall()
    assert [i["status"] for i in issues] == ["resolved", "open"]
    rel = ctx.db.execute("SELECT * FROM relation WHERE type='resolves'").fetchone()
    assert rel["src_id"] == fix and rel["tier"] == "extracted" and rel["rule_id"]


def test_edits_and_installs_become_items_repeated_edits_merge():
    ctx = seed()
    add_record(ctx, "edit", "one", tool="Edit", path="src/a.ts")
    add_record(ctx, "edit", "two", tool="Edit", path="src/a.ts")
    add_record(ctx, "cmd", "npm install --save-dev vitest", tool="Bash")
    classify_pending(ctx.db)
    assert count(ctx.db, "SELECT COUNT(*) n FROM item WHERE kind='implementation'") == 1
    assert count(ctx.db, "SELECT COUNT(*) n FROM item_evidence WHERE role='support'") == 1
    dep = ctx.db.execute("SELECT title FROM item WHERE kind='dependency'").fetchone()
    assert dep["title"] == "Dependency: vitest"


def test_one_current_summary_per_session_versioning():
    ctx = seed()
    add_record(ctx, "prompt", "Please add unit tests for the parser.")
    classify_pending(ctx.db)
    add_record(ctx, "edit", "x", tool="Edit", path="src/p.ts")
    classify_pending(ctx.db)
    rows = ctx.db.execute("SELECT version,is_current FROM summary ORDER BY version").fetchall()
    assert [(r["version"], r["is_current"]) for r in rows] == [(1, 0), (2, 1)]
    assert classify_pending(ctx.db).summaries == 0


def test_supersession_user_switch_reversible():
    ctx = seed()
    a = add_record(ctx, "decision", "Q: DB? -> A: SQLite", at=1000)
    add_record(ctx, "prompt", "Let's switch to Postgres instead of SQLite.", at=2000)
    st = classify_pending(ctx.db)
    assert st.supersedes == 1
    old = ctx.db.execute("SELECT id,status FROM item WHERE primary_record_id=?", (a,)).fetchone()
    assert old["status"] == "superseded"
    rel = ctx.db.execute("SELECT * FROM relation WHERE type='supersedes'").fetchone()
    assert rel["dst_id"] == old["id"] and rel["tier"] == "extracted" and rel["rule_id"]
    assert count(ctx.db, "SELECT COUNT(*) n FROM source_record") == 2  # raw untouched
    assert detect_supersession(ctx.db, ctx.project_id, 9).supersedes == 0  # idempotent
    assert revert_relation(ctx.db, rel["id"], 10)
    assert ctx.db.execute("SELECT status FROM item WHERE id=?", (old["id"],)).fetchone()["status"] == "open"


def test_conflict_without_signal_flags_but_keeps_status():
    ctx = seed()
    add_record(ctx, "assistant", "We decided to use SQLite for storage.", at=1000)
    add_record(ctx, "assistant", "We decided to use Postgres for storage.", at=2000)
    st = classify_pending(ctx.db)
    assert st.conflicts == 1 and st.supersedes == 0
    assert count(ctx.db, "SELECT COUNT(*) n FROM item WHERE status='superseded'") == 0
    assert count(ctx.db, "SELECT COUNT(*) n FROM relation WHERE type='conflicts_with' AND tier='extracted'") == 1


def test_decision_facts_subject_objects_negated_tails():
    f = decision_facts("Switch to Postgres instead of SQLite", "")
    assert (f.subject, f.objects) == ("storage", ["postgres"])
    assert decision_facts("Don't use Redis", "").negative is True
    assert decision_facts("Q: Test runner? -> A: node:test", "").subject == "test-framework"
