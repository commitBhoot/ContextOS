"""Extraction fixes F2-F7 (design 08). All text is invented and neutral."""
from __future__ import annotations

import json

from contextos.classify import RecordRow, classify_pending, extract_candidates
from contextos.classify.segment import segment

from helpers import add_record, count, seed


def rec(kind, body, *, role=None, tool=None, path=None, meta=None, session_id=1):
    return RecordRow(1, 1, session_id, kind, role if role is not None else {"prompt": "user", "assistant": "assistant"}.get(kind),
                     tool, path, 1, 1000, body, "h", json.dumps(meta) if meta is not None else None)


def kinds(cands):
    return [(c.kind, c.title) for c in cands]


# F2 ---------------------------------------------------------------------------------------------------------
def test_f2_system_records_yield_nothing():
    assert extract_candidates(rec("system", "You must never commit.", role="system")) == []
    assert extract_candidates(rec("prompt", "You must never commit changes today.", meta={"origin": "agent_message"})) == []


def test_f2_marker_regex_gates_untagged_agent_text():
    assert extract_candidates(rec("prompt", "<agent-message>You must never commit changes today.</agent-message>")) == []
    assert extract_candidates(rec("prompt", "<task-notification>The worker said: never touch the cache file.")) == []


def test_f2_sidechain_text_ignored_but_tool_rules_kept():
    side = {"isSidechain": True}
    assert extract_candidates(rec("assistant", "I added a parser for the config files.", meta=side)) == []
    got = extract_candidates(rec("tool_call", "{}", role="tool", tool="Write", path="src/x.py", meta=side))
    assert [c.kind for c in got] == ["implementation"]


def test_f2_human_text_after_reminder_blocks_is_kept():
    body = "<system-reminder>Be terse.</system-reminder>\nPlease never rename the config loader module."
    got = extract_candidates(rec("prompt", body))
    assert [c.kind for c in got] == ["constraint"]
    assert "reminder" not in got[0].title


# F3 ---------------------------------------------------------------------------------------------------------
def test_f3_bold_lead_in_and_markdown_stripped():
    (u,) = segment("- **Cache.** The loader reads `app.config.ts` first.")
    assert u.lead_in == "Cache"
    assert u.sentences == ["The loader reads app.config.ts first."]


def test_f3_labels_tables_fragments_and_chatter_yield_nothing():
    (u,) = segment("**Why we split it:**\n- **Reason.** The module grew past a thousand lines.")
    assert u.label == "Why we split it"
    assert segment("| a | 2 |\n|---|---|") == []
    assert all(not x.sentences for x in segment("I'm checking that now.\n\nIs this right?\n\n```\ncode block here ok fine\n```"))


def test_f3_no_split_inside_file_names_versions_or_abbreviations():
    (u,) = segment("The parser (v1.2) reads data.json, e.g. when the cache is cold. Then the process exits cleanly afterwards.")
    assert len(u.sentences) == 2 and u.sentences[0].endswith("is cold.")


# F4 ---------------------------------------------------------------------------------------------------------
def test_f4_issue_label_gives_issue_with_lead_in_title():
    got = extract_candidates(rec("assistant", "**Still broken:**\n- **Export.** CSV export drops the header row."))
    assert kinds(got) == [("issue", "Export: CSV export drops the header row.")]


def test_f4_decision_label_gives_decision():
    got = extract_candidates(rec("assistant", "**Decisions I made:**\n- **Queue:** one worker per host."))
    assert [c.kind for c in got] == ["decision"]


def test_f4_bold_lead_in_on_paragraph_acts_as_its_own_label():
    got = extract_candidates(rec("assistant", "**Caveat.** The importer ignores hidden folders entirely.\n\nPlain closing paragraph here."))
    assert [c.kind for c in got] == ["issue"]


# F5 ---------------------------------------------------------------------------------------------------------
def test_f5_issue_survives_a_passing_tests_sentence_and_resolved_one_does_not():
    got = extract_candidates(rec("assistant", "All 12 tests pass. Import still fails on empty files."))
    assert [c.kind for c in got] == ["issue"]
    assert extract_candidates(rec("assistant", "The flaky timeout is fixed.")) == []


def test_f5_several_items_per_record_capped_at_eight():
    body = "\n".join(f"- **Item {i}.** The component number {i} is missing its handler." for i in range(12))
    assert len(extract_candidates(rec("assistant", "**Gaps:**\n" + body))) == 8


def test_f5_resolution_needs_two_shared_tokens():
    ctx = seed()
    add_record(ctx, "toolerr", "ENOENT: cursor file missing", tool="Bash", at=1000)
    add_record(ctx, "assistant", "Fixed the unrelated banner colour.", at=2000)
    classify_pending(ctx.db)
    assert count(ctx.db, "SELECT COUNT(*) n FROM item WHERE kind='issue' AND status='resolved'") == 0
    add_record(ctx, "assistant", "Fixed the missing cursor file handling.", at=3000)
    classify_pending(ctx.db)
    assert count(ctx.db, "SELECT COUNT(*) n FROM item WHERE kind='issue' AND status='resolved'") == 1


# F6 ---------------------------------------------------------------------------------------------------------
def test_f6_constraint_clause_in_human_text_only():
    text = "Keep the diff small; never edit the shared module directly."
    assert [c.kind for c in extract_candidates(rec("prompt", text))] == ["constraint"]
    assert "constraint" not in [c.kind for c in extract_candidates(rec("assistant", text))]


# F7 ---------------------------------------------------------------------------------------------------------
def test_f7_single_sentence_bullet_has_empty_body_and_duplicates_merge():
    (c,) = extract_candidates(rec("assistant", "**Gaps:**\n- **Export.** CSV export drops the header row."))
    assert c.body == ""
    ctx = seed()
    add_record(ctx, "assistant", "**Gaps:**\n- **Export.** CSV export drops the header row.")
    add_record(ctx, "assistant", "**Gaps:**\n- **Export:** CSV export drops the header row!", at=1_700_000_005_000)
    classify_pending(ctx.db)
    assert count(ctx.db, "SELECT COUNT(*) n FROM item WHERE kind='issue'") == 1


def test_f7_title_is_clipped_without_markdown():
    (c,) = extract_candidates(rec("assistant", "**Gaps:**\n- **Big.** " + "The `thing` is missing and " * 20 + "that is all."))
    assert len(c.title) <= 200 and "**" not in c.title and "`" not in c.title
