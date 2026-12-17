"""Read a Claude Code transcript JSONL into numbered, already-redacted entries.

Reuses the ingest adapter's line mapping (``map_transcript_line``) and its origin tagging, so human prompts are told
apart from agent/harness text the same way the rest of ContextOS does. Every string leaves this module redacted.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from contextos.ingest.redact import redact
from contextos.ingest.transcript_adapter import map_transcript_line

__all__ = ["Entry", "load_entries", "parse_lines", "red"]

EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_INTERRUPT = "[Request interrupted by user"


_WS = re.compile(r"\s")
# Characters of each body kept in history.md (head + tail; the middle is omitted). Redaction is the slow part of a
# save (~4 MB/s), so bodies are clipped *before* redacting; tool output dominates transcripts and is kept shortest.
_PRECLIP = {"tool_result": 4000, "tool_call": 6000, "system": 4000}
_PRECLIP_DEFAULT = 20000
_CUT_SLACK = 500


def red(s: str | None) -> str:
    return redact(s).body if s else ""


def red_bounded(s: str, keep: int) -> str:
    """Redact, but skip the middle of very long text (it is clipped from history.md anyway) to keep saves fast.

    Cuts land on whitespace so no token-like secret is split; text containing a private key is redacted whole.
    """
    if len(s) <= keep + 2 * _CUT_SLACK or "PRIVATE KEY" in s:
        return red(s)
    head_end = keep * 2 // 3
    m = _WS.search(s, head_end, head_end + _CUT_SLACK)
    head_end = m.start() if m else head_end
    tail_start = len(s) - (keep - keep * 2 // 3)
    ws = [w.start() for w in _WS.finditer(s, max(tail_start - _CUT_SLACK, head_end), tail_start)]
    tail_start = ws[-1] if ws else tail_start
    if not m or not ws:  # no whitespace near a cut: redact everything rather than risk splitting a secret
        return red(s)
    return red(s[:head_end]) + f"\n[... {tail_start - head_end} chars omitted ...]\n" + red(s[tail_start:])


@dataclass
class Entry:
    part: int
    kind: str                 # human | assistant | tool_call | tool_result | system | compact_summary
    body: str                 # redacted
    ts: str = ""
    tool: str | None = None
    path: str | None = None   # redacted
    command: str | None = None  # redacted shell command for SHELL_TOOLS
    tool_use_id: str | None = None
    is_error: bool = False
    sidechain: bool = False
    detail: str = ""          # origin / extra label for history headers
    human_text: str = ""      # redacted human portion of a human entry


def _command_of(body: str) -> str | None:
    try:
        inp = json.loads(body)
    except ValueError:
        return None
    if isinstance(inp, dict) and isinstance(inp.get("command"), str):
        return inp["command"]
    return None


def parse_lines(lines: list[bytes]) -> list[Entry]:
    out: list[Entry] = []
    offset = 0
    for raw in lines:
        line_offset = offset
        offset += len(raw)
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue  # partial trailing line (transcript may lag) or junk
        if not isinstance(obj, dict):
            continue
        try:
            recs = map_transcript_line(obj, "transcript.jsonl", line_offset)
        except Exception:  # noqa: BLE001 - one odd line must not lose the rest
            continue
        sidechain = obj.get("isSidechain") is True
        compact = obj.get("isCompactSummary") is True
        meta_line = obj.get("isMeta") is True
        ts = obj["timestamp"] if isinstance(obj.get("timestamp"), str) else ""
        for r in recs:
            keep = _PRECLIP.get(r.kind, _PRECLIP_DEFAULT)
            e = Entry(part=len(out) + 1, kind="system", body=red_bounded(r.body, keep), ts=ts, sidechain=sidechain)
            meta = r.meta or {}
            if r.kind == "prompt":
                text = r.body[int(meta.get("text_offset") or 0):].strip()
                if compact:
                    e.kind = "compact_summary"
                elif meta_line or sidechain or text.startswith(_INTERRUPT):
                    e.detail = "meta" if meta_line else "interrupt" if not sidechain else "subagent_prompt"
                else:
                    e.kind = "human"
                    e.human_text = red_bounded(text, _PRECLIP_DEFAULT)
            elif r.kind == "system":
                e.detail = str(meta.get("origin") or "")
            elif r.kind == "assistant":
                e.kind = "assistant"
            elif r.kind == "tool_call":
                e.kind, e.tool, e.path = "tool_call", r.tool, red(r.path) or None
                e.tool_use_id = meta.get("tool_use_id") if isinstance(meta.get("tool_use_id"), str) else None
                if r.tool in SHELL_TOOLS:
                    cmd = _command_of(r.body)
                    e.command = red(cmd) if cmd else None
            elif r.kind == "tool_result":
                e.kind = "tool_result"
                e.tool_use_id = meta.get("tool_use_id") if isinstance(meta.get("tool_use_id"), str) else None
                e.is_error = meta.get("is_error") is True
            else:
                e.detail = str(r.kind)
            out.append(e)
    return out


def load_entries(path: str) -> list[Entry]:
    with open(path, "rb") as f:
        data = f.read()
    return parse_lines(data.splitlines(keepends=True))
