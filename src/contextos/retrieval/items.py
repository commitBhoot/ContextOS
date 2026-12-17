"""Compact output items and refs (03-mcp-api 1.2, 01-architecture 5)."""
from __future__ import annotations

import sqlite3

from .router import Candidate, rows
from .util import adapter_code, round2, sess8, to_day, to_iso, trunc_marker

TEXT_CAP = 600


def item_id(c: Candidate) -> str:
    return f"{'it' if c.type == 'item' else 'su' if c.type == 'summary' else 'sr'}_{c.id}"


def compact_ref(c: Candidate) -> str:
    """Compact ref `adapter:session:locator`. Generated rows without a record use gen:."""
    if c.adapter and c.source_ref:
        return f"{adapter_code(c.adapter)}:{sess8(c.session_ext)}:{c.source_ref}"
    return f"gen:{sess8(c.session_ext)}:{item_id(c).replace('_', '=', 1)}"


def ctx_ref(project: dict, c: Candidate) -> str:
    """Inline compiler ref `[ctx:<project>/<session8>#<i|r|s>:<id>@<date> <tier>]`."""
    t = "i" if c.type == "item" else "s" if c.type == "summary" else "r"
    return f"[ctx:{project['project_key'][:8]}/{sess8(c.session_ext)}#{t}:{c.id}@{to_day(c.ts)} {c.tier}]"


def to_item(c: Candidate, *, max_text: int | None = None, text: str | None = None, with_path: bool = False,
            score: float | None = None) -> dict:
    raw = text if text is not None else c.text
    shown = f"[gen] {raw}" if c.tier == "generated" and not raw.startswith("[gen]") else raw
    it: dict = {
        "id": item_id(c), "tier": c.tier, "cat": [x["category"] for x in c.cats[:3]],
        "score": round2(score if score is not None else c.score), "ref": compact_ref(c), "ts": to_iso(c.ts),
        "text": trunc_marker(shown, max_text if max_text is not None else TEXT_CAP),
    }
    if c.type == "item":
        it["kind"] = c.kind
        it["status"] = c.status
    if c.type == "record":
        it["kind"] = c.kind
    if c.type == "item" and c.confidence < 0.7:
        it["conf"] = round2(c.confidence)
    if with_path and c.path:
        it["p"] = c.path
    return it


def src_for(db: sqlite3.Connection, c: Candidate) -> list[str]:
    """Up to 5 provenance ids for generated entries (summary_input / item_evidence)."""
    if c.tier != "generated":
        return []
    if c.type == "summary":
        rs = rows(db, "SELECT input_type AS t, input_id AS id FROM summary_input WHERE summary_id = ? LIMIT 5", [c.id])
        return [f"{'it' if r['t'] == 'item' else 'sr' if r['t'] == 'record' else 'su'}_{r['id']}" for r in rs]
    if c.type == "item":
        rs = rows(db, "SELECT record_id AS id FROM item_evidence WHERE item_id = ? LIMIT 5", [c.id])
        return [f"sr_{r['id']}" for r in rs]
    return []
