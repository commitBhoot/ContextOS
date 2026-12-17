"""Unit tests for the matching logic in tools/eval_extraction.py (synthetic strings only)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

from eval_extraction import match_items, tokens  # noqa: E402


def _item(kind, text):
    return {"kind": kind, "text": text}


def test_exact_match():
    text = "use the widget cache for lookups"
    result = match_items([_item("decision", text)], [_item("decision", text)])
    assert result["matched"] == [(0, 0)]
    assert result["unmatched_expected"] == []
    assert result["unmatched_actual"] == []


def test_markdown_markers_are_stripped():
    assert tokens("**never** modify the source") == tokens("never modify the source")
    assert tokens("- # Heading words") == tokens("heading words")
    result = match_items(
        [_item("constraint", "never modify the source store")],
        [_item("constraint", "**Never** modify the `source` store")],
    )
    assert result["matched"] == [(0, 0)]


def test_kind_mismatch_is_strict_miss_but_agnostic_match():
    e = [_item("decision", "use the queue for retries")]
    a = [_item("issue", "use the queue for retries")]
    strict = match_items(e, a)
    assert strict["matched"] == []
    assert strict["unmatched_expected"] == [0]
    assert strict["unmatched_actual"] == [0]
    agnostic = match_items(e, a, kind_agnostic=True)
    assert agnostic["matched"] == [(0, 0)]


def test_containment_match_for_short_expected_text():
    # Jaccard is 2/11 here, so only containment of the shorter set (2/2) can match.
    e = [_item("decision", "use sqlite")]
    a = [_item("decision", "use sqlite with fts5 for full text search across every source")]
    assert match_items(e, a)["matched"] == [(0, 0)]


def test_unrelated_text_does_not_match():
    result = match_items([_item("fact", "alpha beta gamma")], [_item("fact", "delta epsilon zeta")])
    assert result["matched"] == []


def test_greedy_one_to_one_each_actual_used_once():
    # Two gold items that both resemble one actual item: only one pair may match.
    e = [_item("fact", "retry budget is three"), _item("fact", "retry budget is three attempts")]
    a = [_item("fact", "retry budget is three")]
    result = match_items(e, a)
    assert result["matched"] == [(0, 0)]
    assert result["unmatched_expected"] == [1]
    assert result["unmatched_actual"] == []


def test_greedy_prefers_best_scoring_pair():
    # The first actual item matches with a lower score; the greedy pass must pick the exact one.
    e = [_item("fact", "alpha beta gamma delta")]
    a = [
        _item("fact", "alpha beta gamma delta epsilon zeta"),
        _item("fact", "alpha beta gamma delta"),
    ]
    result = match_items(e, a)
    assert result["matched"] == [(0, 1)]
    assert result["unmatched_actual"] == [0]


def test_empty_text_never_matches():
    assert match_items([_item("fact", "")], [_item("fact", "")])["matched"] == []


def test_split_gold_even_odd_by_file_order():
    from eval_extraction import split_gold
    gold = {(f"r{i}", "s"): {"expected": []} for i in range(5)}
    assert [k[0] for k in split_gold(gold, "even")] == ["r0", "r2", "r4"]
    assert [k[0] for k in split_gold(gold, "odd")] == ["r1", "r3"]
    assert split_gold(gold, "all") is gold


def test_load_actual_credits_item_to_every_evidence_record():
    import sqlite3
    from eval_extraction import load_actual
    db = sqlite3.connect(":memory:")
    db.executescript("""
      create table item(id integer primary key, kind text, title text, body text, rule_id text);
      create table source_record(id integer primary key, source_ref text, stream_key text);
      create table item_evidence(item_id int, record_id int);
      insert into item values (1,'issue','A thing broke','', 'r');
      insert into source_record values (1,'ref1','s1'),(2,'ref2','s2');
      insert into item_evidence values (1,1),(1,2);""")
    out = load_actual(db)
    assert set(out) == {("ref1", "s1"), ("ref2", "s2")}
