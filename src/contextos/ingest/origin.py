"""Shared origin detection for user-role text (design 08, fix F1).

Agent-to-agent and harness text arrives in user-role lines/events. It is tagged (kind/role/meta only; the body is
never altered) so downstream extraction does not treat it as something the human said.
Used by BOTH the transcript adapter and the Context Mode adapter.
"""
from __future__ import annotations

import re
from typing import Any

__all__ = ["ORIGINS", "classify_user_text", "apply_origin"]

ORIGINS = ("agent_message", "task_notification", "system_reminder", "harness_notice", "command", "subagent_prompt")

# Leading markers (after optional whitespace). Order matters only for readability; they are disjoint.
_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("agent_message", re.compile(
        r"<agent-message|<teammate-message|<cross-session-message|<inter-session|"
        r"Another Claude session sent a message|"
        r"\[(?:inter-session|cross-session|agent|teammate) message|\[message from (?:session|agent|teammate)",
        re.IGNORECASE)),
    ("task_notification", re.compile(r"<task-notification")),
    ("system_reminder", re.compile(r"<system-reminder")),
    ("harness_notice", re.compile(r"\[SYSTEM NOTIFICATION")),
    ("command", re.compile(r"<command-|<local-command|Caveat:")),
)
_LEADING_WS = re.compile(r"\s*")
_REMINDER_BLOCK = re.compile(r"\s*<system-reminder>.*?</system-reminder>", re.DOTALL)
_MIN_HUMAN_CHARS = 20


def classify_user_text(text: str, *, sidechain: bool = False) -> tuple[str | None, int | None]:
    """Return (origin, text_offset).

    origin None => human prompt (kept as prompt/user). A non-None origin => system text, except when
    origin is None and text_offset is set: a human message preceded by leading reminder blocks; text_offset is
    the index where the human text starts.
    """
    if sidechain:
        return "subagent_prompt", None
    start = _LEADING_WS.match(text).end()  # type: ignore[union-attr]
    rest = text[start:]
    for origin, pat in _MARKERS:
        if pat.match(rest):
            if origin == "system_reminder":
                pos = 0
                while (m := _REMINDER_BLOCK.match(text, pos)) is not None:
                    pos = m.end()
                if pos > 0:
                    tail = text[pos:]
                    if len(re.sub(r"\s", "", tail)) >= _MIN_HUMAN_CHARS:
                        return None, pos + _LEADING_WS.match(tail).end()  # type: ignore[union-attr]
            return origin, None
    return None, None


def apply_origin(text: str, kind: str, role: str, meta: dict[str, Any], *,
                 sidechain: bool = False) -> tuple[str, str, dict[str, Any]]:
    """Tag a prompt/user record. Returns (kind, role, meta); meta is copied only when changed."""
    origin, offset = classify_user_text(text, sidechain=sidechain)
    if origin is not None:
        return "system", "system", {**meta, "origin": origin}
    if offset is not None:
        return kind, role, {**meta, "text_offset": offset}
    return kind, role, meta
