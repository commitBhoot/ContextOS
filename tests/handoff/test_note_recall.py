"""What a resumed session gets asked must survive in the note: decisions, results, state, and how to search."""
from __future__ import annotations

from contextos.handoff import NOTE_LIMIT
from contextos.handoff.render import render_note
from contextos.handoff.transcript import load_entries
from handoff_fixtures import SECRET, assistant, call, human, result, write_jsonl

FILLER = ("I continued with the small cleanup and everything looks fine so far, with nothing else worth reporting "
          "from this step; the work goes on as planned and the files read the same as before. ")


def _note(tmp_path, lines, limit=NOTE_LIMIT):
    ents = load_entries(write_jsonl(tmp_path / "t.jsonl", lines))
    return render_note(ents, "/h/history.md", "now", "compaction (auto)", limit)


def _long_session(early: list) -> list:
    lines = list(early)
    for i in range(120):   # far more turns than fit; none carries a result or a decision
        lines += [human("please carry on with the cleanup"), call("Bash", f"c{i}", command="ls"), result(f"c{i}", "ok"),
                  assistant(FILLER * 2)]
    return lines + [human("what is left to do"), assistant("Remaining: write the release notes, then tag it.")]


def test_header_says_to_search_history_before_not_found(tmp_path):
    note = _note(tmp_path, [human("start the importer"), assistant("Started the importer. " * 6)])
    head = note.split("\n## ")[0]
    assert "/h/history.md" in head and "grep" in head and '"not found"' in head
    assert "'| human |'" in head and "[pN]" in head          # where decisions live, how part markers map


def test_early_decision_and_result_survive_a_long_session(tmp_path):
    early = [
        human("Decision: use Postgres for the store, never SQLite, and keep all data on this machine."),
        assistant("Noted, Postgres it is. " + FILLER),
        human("run the benchmark"),
        call("Bash", "b0", command="bench"), result("b0", "done"),
        assistant("**The benchmark finished: p95 latency is 42 ms against the 50 ms target.** " + FILLER),
    ]
    note = _note(tmp_path, _long_session(early))
    assert len(note) <= NOTE_LIMIT
    assert "use Postgres for the store, never SQLite" in note      # the user's own decision, verbatim
    assert "p95 latency is 42 ms against the 50 ms target" in note  # a measured result from far back
    assert "write the release notes" in note                        # current state
    timeline = note.split("## Conversation so far")[1].split("\n## ")[0]
    assert timeline.count("I continued with the small cleanup") < 10  # filler does not crowd them out


def test_bare_yes_shows_what_it_agreed_to(tmp_path):
    lines = [human("the cache keeps serving stale pages"),
             assistant("I found why: entries never expire. " + FILLER + "Should I switch the cache off for now?"),
             human("yes")]
    note = _note(tmp_path, lines)
    assert 'user: "yes" (replying to: "Should I switch the cache off for now?")' in note


def test_latest_user_message_always_shown(tmp_path):
    note = _note(tmp_path, _long_session([]) + [human("ok")])
    assert 'user: "ok"' in note


def test_units_read_on_their_own():
    from contextos.handoff.render import _units
    text = ("**Done.** Results are in, see [the report](docs/r.md).\n\n| Metric | Before | After |\n|---|---|---|\n"
            "| Recall | 0.31 | **0.58** |\n\n```\ncode is skipped\n```\n- A bullet that stays whole.")
    units = dict(_units(text))
    assert "Recall: Before 0.31, After 0.58" in units                 # table row keeps its column names
    assert "Results are in, see the report." in units                 # link target dropped, label kept
    assert units["Recall: Before 0.31, After 0.58"] is True            # emphasis remembered
    assert "A bullet that stays whole." in units and not any("code is skipped" in u for u in units)


def test_compaction_summary_feeds_the_note_and_stays_redacted(tmp_path):
    digest = ("This session is being continued from a previous conversation.\n"
              "1. Primary Request and Intent:\nThe user wants an offline importer; nothing may be uploaded.\n"
              "3. Files and Code Sections:\n- src/x.py: def secret_helper(): pass\n"
              f"5. Problem Solving (measured results):\n- Import of 12,000 rows took 3.4 s. Key {SECRET} rotated.\n")
    lines = [human(digest, isCompactSummary=True)] + _long_session([])
    note = _note(tmp_path, lines)
    assert "(summary written at compaction)" in note
    assert "Import of 12,000 rows took 3.4 s." in note
    assert "secret_helper" not in note and SECRET not in note       # code sections skipped; secrets redacted


def test_small_limits_still_fit(tmp_path):
    lines = _long_session([human("Decision: ship on Friday, not Monday.")])
    for limit in (1200, 3000, NOTE_LIMIT):
        assert len(_note(tmp_path, lines, limit)) <= limit
