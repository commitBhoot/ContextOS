"""F1: agent/harness text in user-role records is tagged kind/role='system' + meta.origin; bodies untouched."""
import json
from pathlib import Path

import pytest

from contextos.core import open_db
from contextos.ingest import ContextModeAdapter, TranscriptAdapter, ingest_source, map_transcript_line
from contextos.ingest.origin import classify_user_text
from ingest_helpers import add_event, create_context_mode_db, user_line

REMINDER = "<system-reminder>\nNote: the build cache was refreshed.\n</system-reminder>"
CASES = {
    "agent_message": '<agent-message from="helper-1">Findings: all modules compile.</agent-message>',
    "task_notification": "<task-notification><task-id>t1</task-id><status>done</status></task-notification>",
    "system_reminder": REMINDER,
    "harness_notice": "[SYSTEM NOTIFICATION - background job finished]",
    "command": "<command-name>/status</command-name>",
}


def _map(text, sidechain=False):
    obj = json.loads(user_line("u1", None, text))
    obj["isSidechain"] = sidechain
    return map_transcript_line(obj, "s.jsonl", 0)[0]


@pytest.mark.parametrize("origin", list(CASES))
def test_each_origin_is_tagged_system_with_body_untouched(origin):
    body = "  \n" + CASES[origin]
    r = _map(body)
    assert (r.kind, r.role, r.meta["origin"], r.body) == ("system", "system", origin, body)


@pytest.mark.parametrize("text", ["Caveat: messages below were generated locally.", "<local-command-stdout>ok</local-command-stdout>"])
def test_other_command_markers(text):
    assert _map(text).meta["origin"] == "command"


def test_human_text_untouched():
    r = _map("Use Postgres for the queue.")
    assert (r.kind, r.role) == ("prompt", "user") and "origin" not in r.meta and "text_offset" not in r.meta


def test_mixed_reminder_then_human_stays_prompt_with_offset():
    body = REMINDER + "\n\nPlease rename the config loader."
    r = _map(body)
    assert (r.kind, r.role) == ("prompt", "user") and "origin" not in r.meta
    assert body[r.meta["text_offset"]:] == "Please rename the config loader."
    assert r.body == body


def test_reminder_with_short_tail_is_system():
    assert _map(REMINDER + "\nok").meta["origin"] == "system_reminder"


def test_sidechain_user_text_is_subagent_prompt():
    r = _map("Please inspect the parser module.", sidechain=True)
    assert (r.kind, r.role, r.meta["origin"]) == ("system", "system", "subagent_prompt")


def test_assistant_text_never_tagged():
    from ingest_helpers import assistant_line
    obj = json.loads(assistant_line("a1", None, [{"type": "text", "text": REMINDER}]))
    r = map_transcript_line(obj, "s.jsonl", 0)[0]
    assert (r.kind, r.role) == ("assistant", "assistant") and "origin" not in r.meta


def test_classifier_unit():
    assert classify_user_text("hello there") == (None, None)
    assert classify_user_text(CASES["agent_message"]) == ("agent_message", None)


def test_context_mode_prompt_path_and_hashes(tmp_path: Path):
    cm = tmp_path / "context.db"
    up = create_context_mode_db(cm)
    add_event(up, kind="prompt", body="Use Postgres for the queue.")
    add_event(up, kind="prompt", body=CASES["agent_message"])
    add_event(up, kind="prompt", body=REMINDER + "\nPlease rename the config loader.")
    add_event(up, kind="cmd", body=REMINDER)  # non-prompt kinds are never retagged
    up.close()
    store = open_db(tmp_path / "store.db")
    for _ in range(2):  # second pass: idempotent
        a = ContextModeAdapter(cm)
        ingest_source(store, a, project_key="p", project_name="P")
        a.close()
    rows = store.execute("SELECT kind, role, body_redacted, content_hash, upstream_meta FROM source_record ORDER BY source_seq").fetchall()
    assert len(rows) == 4
    assert [(r[0], r[1]) for r in rows] == [("prompt", "user"), ("system", "system"), ("prompt", "user"), ("cmd", "tool")]
    assert json.loads(rows[1][4])["origin"] == "agent_message"
    assert json.loads(rows[2][4])["text_offset"] > 0
    assert rows[1][2] == CASES["agent_message"]
    import hashlib
    assert rows[1][3] == hashlib.sha256(CASES["agent_message"].encode()).hexdigest()
    store.close()


def test_transcript_reingest_idempotent(tmp_path: Path):
    d = tmp_path / "projects" / "p"
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text(user_line("u1", None, CASES["task_notification"]) +
                               user_line("u2", "u1", "Use Postgres for the queue."), encoding="utf-8")
    store = open_db(tmp_path / "store.db")
    r1 = ingest_source(store, TranscriptAdapter(d), project_key="p", project_name="P")
    r2 = ingest_source(store, TranscriptAdapter(d), project_key="p", project_name="P")
    assert (r1.inserted, r2.inserted) == (2, 0)
    assert [tuple(r) for r in store.execute("SELECT kind, role FROM source_record ORDER BY source_seq")] == [
        ("system", "system"), ("prompt", "user")]
    store.close()
