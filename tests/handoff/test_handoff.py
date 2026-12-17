from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from contextos.handoff import NOTE_LIMIT, cli, store
from contextos.handoff.render import render_note
from contextos.handoff.transcript import load_entries
from handoff_fixtures import SECRET, assistant, call, human, result, sample, write_jsonl


@pytest.fixture(autouse=True)
def _root(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTEXTOS_HANDOFF_DIR", str(tmp_path / "root"))


def _transcript(tmp_path, lines=None, tail=""):
    return write_jsonl(tmp_path / "t.jsonl", sample() if lines is None else lines, tail)


def _save(tmp_path, cwd, sid="sess-1", lines=None, event="PreCompact"):
    payload = {"hook_event_name": event, "session_id": sid, "cwd": cwd, "trigger": "auto", "reason": "clear",
               "transcript_path": _transcript(tmp_path, lines)}
    assert cli.run_hook(payload) is None
    d = store.session_dir(cwd, sid)
    return d


def test_entries_separate_humans_from_harness_text(tmp_path):
    ents = load_entries(_transcript(tmp_path, tail='{"type":"user","uuid":"x"'))  # partial trailing line ignored
    humans = [e.human_text for e in ents if e.kind == "human"]
    assert humans[0].startswith("Please fix the parser bug")
    assert len(humans) == 2
    assert all("reminder" not in h and "agent finished" not in h and "meta injected" not in h for h in humans)
    assert [e.part for e in ents] == list(range(1, len(ents) + 1))


def test_save_redacts_and_note_contents(tmp_path):
    cwd = str(tmp_path / "proj")
    d = _save(tmp_path, cwd)
    hist = open(os.path.join(d, "history.md"), encoding="utf-8").read()
    note = open(os.path.join(d, "note.md"), encoding="utf-8").read()
    for text in (hist, note):
        assert SECRET not in text and "Z" * 24 not in text
        assert "[REDACTED:" in text
    assert "## Part 1 | human" in hist
    assert "RECORD OF PAST WORK" in note and "NOT a new instruction" in note
    assert os.path.join(d, "history.md") in note and '"not found"' in note
    assert "Please fix the parser bug" in note
    assert "Done: parser fixed, tests pass; lint still fails." in note
    assert "/work/proj/src/app/parse.py (parts" in note
    assert "broken.py" not in note                      # write failed -> not listed as edited
    assert "npm run lint" in note and "lint error: unused var" in note
    assert "pytest -q tests/test_parse.py" not in note  # failed, then rerun successfully
    assert "subagent instruction" not in note
    # part numbers in the note point at the matching history section
    ents = load_entries(str(tmp_path / "t.jsonl"))
    lint = next(e for e in ents if e.command == "npm run lint")
    assert f"[part {lint.part}] `npm run lint`" in note
    assert f"## Part {lint.part} | tool_call Bash" in hist


def test_note_size_drops_oldest_first(tmp_path):
    lines = []
    for i in range(60):
        lines.append(human(f"request number {i:03d} " + "word " * 200))
        lines.append(call("Write", f"w{i}", file_path=f"/work/proj/f{i:03d}_" + "d" * 150 + ".py", content="x"))
        lines.append(result(f"w{i}", "ok"))
        lines.append(call("Bash", f"b{i}", command=f"failing-cmd-{i:03d} " + "arg " * 60))
        lines.append(result(f"b{i}", "boom " * 100, error=True))
    lines.append(assistant("final summary " + "z" * 10000))
    ents = load_entries(write_jsonl(tmp_path / "big.jsonl", lines))
    note = render_note(ents, "/h/history.md", "now", "compaction (auto)")
    assert len(note) <= NOTE_LIMIT
    assert "request number 059" in note and "failing-cmd-059" in note
    assert "request number 058" in note and "request number 000" not in note   # older detail dropped first
    assert "final summary" in note and "chars omitted" in note
    assert len(render_note(ents, "/h", "now", "x", limit=1500)) <= 1500


def test_long_bodies_preclipped_but_still_redacted(tmp_path):
    from contextos.handoff.transcript import red_bounded
    filler = "plain words here " * 5000
    text = f"start {SECRET} " + filler + f" end {SECRET} done"
    out = red_bounded(text, 4000)
    assert SECRET not in out and out.count("[REDACTED:api_key]") == 2 and "chars omitted" in out
    nospace = "A" * 30000 + SECRET + "A" * 30000            # no whitespace near the cut: redacted whole
    assert red_bounded(nospace, 4000) == red_bounded(nospace, 10 ** 9)
    key = "-----BEGIN RSA PRIVATE KEY-----\n" + "abcd efgh\n" * 5000 + "-----END RSA PRIVATE KEY-----"
    assert "abcd" not in red_bounded(key, 4000)


def test_sessions_kept_separately(tmp_path):
    cwd = str(tmp_path / "proj")
    d1 = _save(tmp_path, cwd, "sess-A")
    d2 = _save(tmp_path, cwd, "sess-B", lines=[human("second session request text")])
    assert d1 != d2 and os.path.isfile(os.path.join(d1, "note.md")) and os.path.isfile(os.path.join(d2, "note.md"))


def test_session_end_saves_for_any_reason(tmp_path):
    cwd = str(tmp_path / "proj")
    cli.run_hook({"hook_event_name": "SessionEnd", "reason": "logout", "session_id": "s", "cwd": cwd,
                  "transcript_path": _transcript(tmp_path)})
    assert os.path.isfile(os.path.join(store.session_dir(cwd, "s"), "note.md"))


def test_session_start_prints_latest_recent_note(tmp_path):
    cwd = str(tmp_path / "proj")
    start = {"hook_event_name": "SessionStart", "cwd": cwd, "session_id": "new"}
    assert cli.run_hook({**start, "source": "clear"}) is None  # nothing saved yet
    old = _save(tmp_path, cwd, "old", lines=[human("old request from older session")])
    new = _save(tmp_path, cwd, "new1", lines=[human("newest request from latest session")])
    t = time.time()
    os.utime(os.path.join(old, "note.md"), (t - 3600, t - 3600))
    for src in ("startup", "clear", "compact"):
        out = json.loads(cli.run_hook({**start, "source": src}))
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        assert "newest request" in ctx and len(ctx) <= NOTE_LIMIT
    assert cli.run_hook({**start, "source": "resume"}) is None
    os.utime(os.path.join(new, "note.md"), (t - 25 * 3600, t - 25 * 3600))
    os.utime(os.path.join(old, "note.md"), (t - 26 * 3600, t - 26 * 3600))
    assert cli.run_hook({**start, "source": "clear"}) is None  # older than 24h
    assert cli.run_hook({**start, "cwd": str(tmp_path / "other"), "source": "clear"}) is None


def _run(args, cwd, stdin=""):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(args, cwd=cwd, input=stdin.encode(), capture_output=True, env=env, timeout=60,
                          shell=isinstance(args, str))


def test_hook_command_runs_from_other_dir_and_never_fails(tmp_path):
    cmd = cli.hook_command()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    cwd = str(tmp_path / "proj")
    tp = _transcript(tmp_path)
    r = _run(cmd, elsewhere, json.dumps({"hook_event_name": "PreCompact", "trigger": "manual", "session_id": "s1",
                                         "cwd": cwd, "transcript_path": tp}))
    assert r.returncode == 0 and r.stderr == b"", r.stderr
    r = _run(cmd, elsewhere, json.dumps({"hook_event_name": "SessionStart", "source": "compact", "cwd": cwd}))
    assert r.returncode == 0
    assert "Please fix the parser bug" in json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    for bad in ("not json", json.dumps({"hook_event_name": "PreCompact", "cwd": cwd,
                                        "transcript_path": str(tmp_path / "missing.jsonl")})):
        r = _run(cmd, elsewhere, bad)
        assert r.returncode == 0 and r.stdout == b""
        assert len(r.stderr.decode().strip().splitlines()) == 1


def test_settings_cli_from_other_dir(tmp_path):
    script = os.path.join(os.path.dirname(cli.__file__), "__main__.py")
    r = _run([sys.executable, script, "settings"], tmp_path)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert set(data["hooks"]) == {"PreCompact", "Stop", "SessionEnd", "SessionStart"}
    h = data["hooks"]["SessionEnd"][0]["hooks"][0]
    assert h["command"] == cli.hook_command() and h["timeout"] > 1.5
    assert data["hooks"]["SessionStart"][0]["matcher"] == "startup|clear|compact"


def test_install_merges_without_removing(tmp_path):
    proj = tmp_path / "p"
    (proj / ".claude").mkdir(parents=True)
    path = proj / ".claude" / "settings.local.json"
    existing = {"permissions": {"allow": ["Bash(ls)"]},
                "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "echo hi"}]}]}}
    path.write_text(json.dumps(existing), encoding="utf-8")
    cli.install(str(proj))
    cli.install(str(proj))  # idempotent
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["permissions"] == existing["permissions"]
    ss = data["hooks"]["SessionStart"]
    assert ss[0]["hooks"][0]["command"] == "echo hi" and len(ss) == 2
    assert len(data["hooks"]["PreCompact"]) == 1 and len(data["hooks"]["SessionEnd"]) == 1
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        cli.install(str(proj))
    assert path.read_text(encoding="utf-8") == "{broken"


def test_saves_after_each_reply_and_reloads_in_a_new_session(tmp_path, monkeypatch):
    from contextos.handoff.cli import run_hook
    monkeypatch.setenv("CONTEXTOS_HANDOFF_DIR", str(tmp_path / "store"))
    path = write_jsonl(tmp_path / "t.jsonl", [human("the demo is called Atlas"), assistant("noted")])
    assert run_hook({"hook_event_name": "Stop", "cwd": str(tmp_path), "session_id": "a",
                     "transcript_path": str(path)}) is None
    out = run_hook({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(tmp_path)})
    assert "Atlas" in out
    assert run_hook({"hook_event_name": "SessionStart", "source": "resume", "cwd": str(tmp_path)}) is None


def test_write_retries_when_target_is_briefly_held(tmp_path, monkeypatch):
    real, calls = os.replace, []

    def flaky(a, b):
        calls.append(b)
        if len(calls) < 3:
            raise PermissionError(5, "Access is denied")
        real(a, b)

    monkeypatch.setattr(store.os, "replace", flaky)
    path = str(tmp_path / "f.json")
    store._atomic_write(path, "ok")
    assert len(calls) == 3 and open(path, encoding="utf-8").read() == "ok"


def _age(cwd, session, seconds=60):
    """Make a saved note clearly older: two quick saves can share a timestamp on Windows."""
    for name in ("note.md", "carry.json"):
        path = os.path.join(store.session_dir(cwd, session), name)
        then = os.stat(path).st_mtime - seconds
        os.utime(path, (then, then))


def test_short_session_does_not_wipe_a_long_one(tmp_path):
    cwd = str(tmp_path / "proj")
    long = [human("build the Atlas importer"), assistant("Decision: the Atlas importer uses SQLite. " * 3)]
    _save(tmp_path, cwd, "long", lines=long)
    _age(cwd, "long", 120)
    _save(tmp_path, cwd, "short", lines=[human("what is 2 plus 2"), assistant("4")])
    note = store.latest_note(cwd)
    assert "what is 2 plus 2" in note and "build the Atlas importer" in note and "uses SQLite" in note
    assert len(note) <= NOTE_LIMIT
    _age(cwd, "short")
    _save(tmp_path, cwd, "third", lines=[human("unrelated question")])   # survives a chain
    assert "build the Atlas importer" in store.latest_note(cwd)
    _save(tmp_path, cwd, "third", lines=[human("unrelated question")])   # re-saving does not duplicate
    assert store.latest_note(cwd).count("build the Atlas importer") == 1


def test_carried_text_is_bounded(tmp_path):
    cwd = str(tmp_path / "proj")
    for n in range(6):
        note_dir = _save(tmp_path, cwd, f"s{n}", lines=[human(f"task {n}-{i} " + "word " * 200) for i in range(12)])
    note = store.latest_note(cwd)
    assert len(note) <= NOTE_LIMIT and "task 5-11" in note and "From earlier sessions" in note
