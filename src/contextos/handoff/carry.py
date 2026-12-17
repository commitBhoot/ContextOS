"""Carry what earlier sessions established into the next note, so a short session cannot wipe a long one.

Each session directory holds carry.json: short verbatim items (requests, conclusions) from that session plus those it
inherited. Items are already redacted. Newest items survive; nothing is rewritten or summarised.
"""
from __future__ import annotations

import json
import re

from .render import facts
from .transcript import Entry

__all__ = ["own_items", "merge", "section", "load", "KEEP_ITEMS", "RESERVE"]

KEEP_ITEMS = 40
RESERVE = 2500             # characters of the note always available to earlier sessions
_ASK_MAX, _SAID_MAX = 250, 400


def _one(text: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    return s if len(s) <= limit else s[: limit - 3] + "..."


def own_items(entries: list[Entry], session: str, history: str) -> list[dict]:
    f = facts(entries)
    found = [(e.part, "asked", _one(e.human_text, _ASK_MAX)) for e in f.requests]
    found += [(e.part, "answered", _one(e.body, _SAID_MAX))
              for e in f.conclusions + ([f.summary] if f.summary else [])]
    return [{"s": session[:8], "h": history, "k": kind, "t": text} for _, kind, text in sorted(found) if text]


def load(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return [i for i in data if isinstance(i, dict) and all(isinstance(i.get(k), str) for k in "shkt")]
    except (OSError, ValueError, TypeError):
        return []


def merge(inherited: list[dict], own: list[dict]) -> list[dict]:
    """Oldest first; a repeated text keeps only its newest copy."""
    seen: set[str] = set()
    out = []
    for item in reversed(inherited + own):
        if item["t"] not in seen:
            seen.add(item["t"])
            out.append(item)
    return out[:KEEP_ITEMS][::-1]


def section(inherited: list[dict], own: list[dict], budget: int) -> str:
    """Markdown for items this session does not already hold, dropping the oldest to fit."""
    mine = {i["t"] for i in own}
    items = [i for i in inherited if i["t"] not in mine]
    while items:
        lines = ["", "", "## From earlier sessions (oldest first; newer ones supersede older)"]
        lines += [f"- [{i['s']}] {i['k']}: {i['t']}" for i in items]
        lines += ["Earlier full histories:"] + list(dict.fromkeys(f"- [{i['s']}] {i['h']}" for i in items))[-3:]
        text = "\n".join(lines)
        if len(text) <= budget:
            return text
        items.pop(0)
    return ""
