"""Extractive, deterministic session summaries (tier generated, generator 'extractive-v1').

One current summary per (project, scope, scope_ref); a changed input makes a new version.
"""
from __future__ import annotations

import math
import re
import sqlite3
from datetime import datetime, timezone

from .extract import sha256

SUMMARY_GENERATOR = "extractive-v1"
SUMMARY_GENERATOR_VERSION = "1"

_WS = re.compile(r"\s+")


def _clip(s: str, n: int) -> str:
    t = _WS.sub(" ", s).strip()
    return t if len(t) <= n else t[: n - 1] + "…"


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "Z"


def summarize_session(db: sqlite3.Connection, session_id: int, now: int) -> int | None:
    """Return the summary id when a new version was written, None when inputs are unchanged / session empty."""
    recs = db.execute(
        """SELECT id, kind, role, path, occurred_at, body_redacted, redacted_hash FROM source_record
            WHERE session_id=? ORDER BY occurred_at, COALESCE(source_seq,0), id""", (session_id,)).fetchall()
    if not recs:
        return None
    sess = db.execute("SELECT project_id, external_session_id FROM session WHERE id=?", (session_id,)).fetchone()
    if sess is None:
        return None
    items = db.execute("SELECT id, kind, status, title FROM item WHERE session_id=? ORDER BY first_seen_at, id",
                       (session_id,)).fetchall()

    input_hash = sha256("\n".join(
        [f"r{r['id']}:{r['redacted_hash']}" for r in recs] + [f"i{i['id']}:{i['status']}" for i in items]))
    cur = db.execute(
        "SELECT id, version, input_hash FROM summary WHERE project_id=? AND scope='session' AND scope_ref=? AND is_current=1",
        (sess["project_id"], str(session_id))).fetchone()
    if cur is not None and cur["input_hash"] == input_hash:
        return None

    cats = db.execute(
        """SELECT c.category, COUNT(*) AS n FROM classification c JOIN source_record r ON r.id=c.record_id
            WHERE r.session_id=? AND c.category <> 'general' AND c.confidence >= 0.5
            GROUP BY c.category ORDER BY n DESC, c.category LIMIT 5""", (session_id,)).fetchall()

    link_recs: dict[int, None] = {}  # ordered set
    lines: list[str] = []
    lines.append(f"Session {sess['external_session_id']}: {len(recs)} records, "
                 f"{_iso(recs[0]['occurred_at'])} to {_iso(recs[-1]['occurred_at'])}.")
    if cats:
        lines.append("Categories: " + ", ".join(f"{c['category']} ({c['n']})" for c in cats) + ".")
    first_prompt = next((r for r in recs if r["kind"] == "prompt" or r["role"] == "user"), None)
    if first_prompt is not None:
        lines.append(f'First request: "{_clip(first_prompt["body_redacted"], 200)}"')
        link_recs[first_prompt["id"]] = None

    def section(label: str, lst: list[sqlite3.Row]) -> None:
        if not lst:
            return
        lines.append(f"{label} ({len(lst)}):")
        for i in lst[:8]:
            lines.append(f"- {_clip(i['title'], 140)}{' [superseded]' if i['status'] == 'superseded' else ''}")
        if len(lst) > 8:
            lines.append(f"- ... {len(lst) - 8} more")

    section("Decisions", [i for i in items if i["kind"] == "decision"])
    section("Open issues", [i for i in items if i["kind"] == "issue" and i["status"] == "open"])
    section("Resolved issues", [i for i in items if i["kind"] == "issue" and i["status"] == "resolved"])
    section("Constraints", [i for i in items if i["kind"] == "constraint"])
    section("Dependencies", [i for i in items if i["kind"] == "dependency"])
    files: dict[str, int] = {}
    for r in recs:
        if r["path"] and r["kind"] in ("edit", "tool_call") and r["path"] not in files:
            files[r["path"]] = r["id"]
    if files:
        names = list(files)
        lines.append(f"Files touched ({len(names)}): {', '.join(names[:10])}{', ...' if len(names) > 10 else ''}")
        for rid in list(files.values())[:10]:
            link_recs[rid] = None
    last = next((r for r in reversed(recs) if r["kind"] in ("assistant", "prompt")), None)
    if last is not None:
        lines.append(f'Last activity: "{_clip(last["body_redacted"], 160)}"')
        link_recs[last["id"]] = None
    text = "\n".join(lines)

    if cur is not None:
        db.execute("UPDATE summary SET is_current=0 WHERE id=?", (cur["id"],))
    res = db.execute(
        """INSERT INTO summary(project_id,scope,scope_ref,tier,body,version,is_current,generator,generator_version,input_hash,
             input_max_record_id,covers_from,covers_to,token_estimate,token_estimator,created_at)
           VALUES (?,'session',?,'generated',?,?,1,?,?,?,?,?,?,?,'chars/3.5',?)""",
        (sess["project_id"], str(session_id), text, (cur["version"] if cur else 0) + 1, SUMMARY_GENERATOR,
         SUMMARY_GENERATOR_VERSION, input_hash, max(r["id"] for r in recs), recs[0]["occurred_at"],
         recs[-1]["occurred_at"], math.ceil(len(text) / 3.5), now))
    sid = res.lastrowid
    link = "INSERT OR IGNORE INTO summary_input(summary_id,input_type,input_id) VALUES (?,?,?)"
    for rid in link_recs:
        db.execute(link, (sid, "record", rid))
    for i in items:
        db.execute(link, (sid, "item", i["id"]))
    return sid
