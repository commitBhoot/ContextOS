import asyncio
import base64
import hashlib
import json

import pytest

from contextos.handoff import share, store
from contextos.meko.client import MekoError


class FakeMeko:
    """In-memory stand-in. Response shapes are assumed, not recorded from the live service."""

    def __init__(self):
        self.blobs, self.metadata, self.calls = {}, {}, []

    async def call(self, name, args):
        self.calls.append(name)
        if name == "conversation_create":
            return {"id": "c-" + args["session_id"]}
        if name == "artifact_put":
            data = base64.b64decode(args["content_base64"])
            digest = hashlib.sha256(data).hexdigest()
            self.blobs[digest] = data
            return {"content_hash": digest}
        if name == "conversation_update":
            self.metadata[args["conversation_id"]] = args["metadata"]
            return {}
        if name == "conversation_get":
            return {"conversation": {"id": args["conversation_id"],
                                     # the live service sends the metadata back as a Python-style repr
                                     "metadata": str(json.loads(self.metadata.get(args["conversation_id"], "null")))}}
        if name == "artifact_get":
            return {"content_base64": base64.b64encode(self.blobs[args["content_hash"]]).decode()}
        raise AssertionError(name)


def _note(tmp_path, monkeypatch, text):
    monkeypatch.setenv("CONTEXTOS_HANDOFF_DIR", str(tmp_path / "h"))
    cwd = tmp_path / "My Project"
    cwd.mkdir()
    store._atomic_write(f"{store.session_dir(str(cwd), 's1')}/note.md", text)
    return str(cwd)


def test_round_trip_is_byte_exact_and_newest_wins():
    meko = FakeMeko()
    for text in ("first — note\n", "second note ✓\n"):
        asyncio.run(share.push(meko, text, "p", "d"))
        assert asyncio.run(share.pull(meko, "p", "d"))[0] == text


def test_nothing_shared_and_projects_are_separate():
    meko = FakeMeko()
    asyncio.run(share.push(meko, "a", "one", None))
    assert asyncio.run(share.pull(meko, "two", None)) is None


def test_changed_bytes_are_refused():
    meko = FakeMeko()
    digest = asyncio.run(share.push(meko, "real", "p", None))
    meko.blobs[digest] = b"tampered"
    with pytest.raises(MekoError):
        asyncio.run(share.pull(meko, "p", None))


def test_dry_run_scrubs_and_never_connects(tmp_path, monkeypatch, capsys):
    home = "C:\\Users\\someone\\Desktop\\x.py"
    cwd = _note(tmp_path, monkeypatch, f"edited {home}, mail someone@example.com\n")
    monkeypatch.setattr(share, "connect", lambda *_: pytest.fail("dry run connected"))
    assert share.main(["share"], cwd) == 0
    out = capsys.readouterr().out
    assert "nothing sent" in out and "my-project" in out
    assert "someone" not in out


def test_no_note_and_bad_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTEXTOS_HANDOFF_DIR", str(tmp_path))
    assert share.main(["share", "--send"], str(tmp_path)) == 1
    assert share.main(["pull", "--send"], str(tmp_path)) == 2


def test_pointer_found_in_string_or_object():
    pointer = {"handoff_hash": "ab"}
    assert share._find_pointer({"metadata": json.dumps(pointer)}) == pointer
    assert share._find_pointer({"data": [{"metadata": pointer}]}) == pointer
    assert share._find_pointer({"metadata": "handoff_hash not json"}) is None


def test_auto_is_off_until_switched_on(tmp_path, monkeypatch, capsys):
    cwd = _note(tmp_path, monkeypatch, "Saved: 1\nbody\n")
    started = []
    monkeypatch.setattr(share, "_spawn", started.append)
    monkeypatch.setattr(share, "_fetch", lambda *_: pytest.fail("fetched while off"))
    assert share.after_save(cwd, "PreCompact") is False
    assert share.shared_note(cwd) is None
    assert share.main(["auto", "on"], cwd) == 0 and "ON" in capsys.readouterr().out
    assert share.after_save(cwd, "Stop", now=1000) is True
    assert share.after_save(cwd, "Stop", now=1100) is False  # too soon
    assert share.after_save(cwd, "SessionEnd", now=1100) is True
    assert share.main(["auto", "off"], cwd) == 0
    assert share.after_save(cwd, "SessionEnd", now=9000) is False
    assert len(started) == 2


def test_auto_upload_skips_unchanged_and_records_failure(tmp_path, monkeypatch, capsys):
    cwd = _note(tmp_path, monkeypatch, "Saved: 1\nbody\n")
    share.main(["auto", "on"], cwd)
    monkeypatch.setattr(share, "_spawn", lambda _: None)

    async def sent(text, project):
        return hashlib.sha256(text.encode()).hexdigest()

    monkeypatch.setattr(share, "_send", sent)
    assert share.main(["share", "--send", "--auto"], cwd) == 0
    store._atomic_write(f"{store.session_dir(cwd, 's1')}/note.md", "Saved: 2\nbody\n")
    assert share.after_save(cwd, "PreCompact") is False  # only the save time changed

    async def broken(text, project):
        raise MekoError("AUTH", "rejected")

    monkeypatch.setattr(share, "_send", broken)
    assert share.main(["share", "--send", "--auto"], cwd) == 1
    capsys.readouterr()
    share.main(["auto", "status"], cwd)
    assert "rejected" in capsys.readouterr().out


@pytest.mark.parametrize("saved_at,text,used", [
    ("2999-01-01T00:00:00Z", "from the other agent", True),
    ("2000-01-01T00:00:00Z", "from the other agent", False),  # older than the local note
    ("2999-01-01T00:00:00Z", "uploaded from here", False),
])
def test_shared_note_is_used_only_when_newer_and_not_ours(tmp_path, monkeypatch, saved_at, text, used):
    cwd = _note(tmp_path, monkeypatch, "local\n")
    share.main(["auto", "on"], cwd)
    share._update_state(cwd, hash=hashlib.sha256(b"uploaded from here").hexdigest())

    async def fetch(project):
        return text, saved_at

    monkeypatch.setattr(share, "_fetch", fetch)
    got = share.shared_note(cwd)
    assert (got is not None and got.endswith(text)) if used else got is None


def test_unreachable_meko_falls_back(tmp_path, monkeypatch):
    cwd = _note(tmp_path, monkeypatch, "local\n")
    share.main(["auto", "on"], cwd)

    async def fetch(project):
        raise MekoError("TRANSPORT", "down")

    monkeypatch.setattr(share, "_fetch", fetch)
    assert share.shared_note(cwd) is None
