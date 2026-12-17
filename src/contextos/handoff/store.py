"""On-disk layout: <root>/<cwd hash>/sessions/<session id>/{history.md,note.md}; one copy per session."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone

from . import NOTE_LIMIT, NOTE_MAX_AGE_S
from . import carry
from .render import render_history, render_note
from .transcript import load_entries, red

__all__ = ["root_dir", "project_dir", "session_dir", "save", "latest_note"]


def root_dir() -> str:
    env = os.environ.get("CONTEXTOS_HANDOFF_DIR")
    return os.path.abspath(env) if env else os.path.join(os.path.expanduser("~"), ".contextos", "handoff")


def _norm_cwd(cwd: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(cwd)))


def project_dir(cwd: str) -> str:
    h = hashlib.sha256(_norm_cwd(cwd).encode("utf-8")).hexdigest()[:16]
    return os.path.join(root_dir(), h)


def session_dir(cwd: str, session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")[:100].strip(".") or "unknown"
    return os.path.join(project_dir(cwd), "sessions", safe)


def _replace(tmp: str, path: str, attempts: int = 8) -> None:
    """os.replace, retried: Windows refuses it while another program briefly has the target open."""
    for i in range(attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.05 * 2 ** min(i, 4))


def _atomic_write(path: str, text: str) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save(transcript_path: str, cwd: str, session_id: str, event: str) -> tuple[str, str]:
    """Redact, then write history.md and note.md. Returns (history_path, note_path)."""
    entries = load_entries(transcript_path)  # every string is redacted here, before anything is written
    sdir = session_dir(cwd, session_id)
    hist = os.path.join(sdir, "history.md")
    note = os.path.join(sdir, "note.md")
    saved = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    header = {"session": red(session_id), "cwd": red(cwd), "saved": saved, "event": event,
              "parts": str(len(entries))}
    _atomic_write(os.path.join(project_dir(cwd), "cwd.txt"), red(cwd) + "\n")
    _atomic_write(hist, render_history(entries, header))
    own = carry.own_items(entries, session_id, hist)
    carried_path = os.path.join(sdir, "carry.json")
    # Keep what this session inherited before, and add what the latest other session knows.
    inherited = carry.merge(carry.load(carried_path), _latest_other_items(cwd, sdir))
    text = render_note(entries, hist, saved, event, NOTE_LIMIT - (carry.RESERVE if inherited else 0))
    text += carry.section(inherited, own, NOTE_LIMIT - len(text))
    _atomic_write(carried_path, json.dumps(carry.merge(inherited, own), ensure_ascii=False))
    _atomic_write(note, text)
    return hist, note


def _latest_other_items(cwd: str, own_dir: str, max_age: float = NOTE_MAX_AGE_S) -> list[dict]:
    base = os.path.join(project_dir(cwd), "sessions")
    best: tuple[float, str] | None = None
    try:
        dirs = list(os.scandir(base))
    except OSError:
        return []
    for d in dirs:
        if _norm_cwd(d.path) == _norm_cwd(own_dir):
            continue
        p = os.path.join(d.path, "carry.json")
        try:
            m = os.stat(p).st_mtime
        except OSError:
            continue
        if time.time() - m <= max_age and (best is None or m > best[0]):
            best = (m, p)
    return carry.load(best[1]) if best else []


def latest_note(cwd: str, now: float | None = None, max_age: float = NOTE_MAX_AGE_S) -> str | None:
    base = os.path.join(project_dir(cwd), "sessions")
    try:
        dirs = list(os.scandir(base))
    except OSError:
        return None
    best: tuple[float, str] | None = None
    for d in dirs:
        p = os.path.join(d.path, "note.md")
        try:
            m = os.stat(p).st_mtime
        except OSError:
            continue
        if best is None or m > best[0]:
            best = (m, p)
    if best is None or (now if now is not None else time.time()) - best[0] > max_age:
        return None
    with open(best[1], encoding="utf-8") as f:
        text = f.read()
    return text[:NOTE_LIMIT] if text.strip() else None
