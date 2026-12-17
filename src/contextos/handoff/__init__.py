"""Handoff: save the conversation before Claude Code compacts or clears, then re-inject a short factual note.

Stdlib only, no network, no LLM. Entry point: ``python -m contextos.handoff {hook,settings,install}``.
"""
from __future__ import annotations

__all__ = ["NOTE_LIMIT", "NOTE_MAX_AGE_S"]

NOTE_LIMIT = 9000          # characters; SessionStart additionalContext is capped at 10000
NOTE_MAX_AGE_S = 24 * 3600
