import re

from contextos.classify import CATEGORIES, CLASSIFIER_VERSION, RULES, classify_record
from fixture import LABELLED


def rec(kind, body, **extra):
    return {"kind": kind, "role": None, "tool": None, "path": None, "body_redacted": body, **extra}


def fx_rec(f):
    return rec(f.kind, f.body, tool=f.tool, path=f.path)


def test_rules_are_data_with_unique_ids_and_a_version():
    assert re.match(r"^rules-v\d+", CLASSIFIER_VERSION)
    assert len({r.id for r in RULES}) == len(RULES)
    for r in RULES:
        assert r.category in CATEGORIES and 0 < r.weight <= 1


def test_single_and_multi_label_classification():
    assert classify_record(rec("toolerr", "boom"))[0].category == "debugging"
    assert classify_record(rec("decision", "Q: DB? -> A: SQLite"))[0].category == "decisions"
    multi = [c.category for c in classify_record(rec("assistant", "Fixed the failing test; the test suite now passes."))]
    assert "debugging" in multi and "testing" in multi, multi
    res = [c.category for c in classify_record(rec("edit", "x", tool="Edit", path="a/b.test.ts"))]
    assert "testing" in res and "development" in res


def test_fallback_is_general_with_rule_id_confidence_in_range_max_3_labels():
    g = classify_record(rec("prompt", "hello there"))
    assert [(c.category, c.rule_id) for c in g] == [("general", "general.fallback")]
    for f in LABELLED:
        out = classify_record(fx_rec(f))
        assert 1 <= len(out) <= 3
        for c in out:
            assert 0 <= c.confidence <= 1 and c.rule_id


def test_fixture_per_category_precision_recall_informational(capsys):
    assert len(LABELLED) >= 30
    tp = {c: 0 for c in CATEGORIES}
    fp = dict(tp)
    fn = dict(tp)
    for f in LABELLED:
        pred = {c.category for c in classify_record(fx_rec(f))}
        gold = set(f.labels)
        for c in CATEGORIES:
            if c in pred and c in gold:
                tp[c] += 1
            elif c in pred:
                fp[c] += 1
            elif c in gold:
                fn[c] += 1

    def ratio(a, b):
        return f"{a / b:.2f}" if b else "nan"

    lines = [f"# classifier {CLASSIFIER_VERSION} on {len(LABELLED)}-record hand-labelled fixture "
             "(FIXTURE-ONLY numbers, not a benchmark)"]
    for c in CATEGORIES:
        lines.append(f"#  {c:<13} P={ratio(tp[c], tp[c] + fp[c])} R={ratio(tp[c], tp[c] + fn[c])} "
                     f"(tp={tp[c]} fp={fp[c]} fn={fn[c]})")
    T, P, G = sum(tp.values()), sum(tp.values()) + sum(fp.values()), sum(tp.values()) + sum(fn.values())
    lines.append(f"#  micro          P={ratio(T, P)} R={ratio(T, G)}")
    with capsys.disabled():
        print("\n" + "\n".join(lines))
