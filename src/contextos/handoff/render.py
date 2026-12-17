"""Render history.md (numbered parts) and the extractive handoff note. Inputs are already-redacted entries."""
from __future__ import annotations

import re
import heapq
from dataclasses import dataclass
from functools import lru_cache

from . import NOTE_LIMIT
from .transcript import EDIT_TOOLS, Entry

__all__ = ["render_history", "render_note", "facts"]

_REQ_COUNT = 10
_FILES_COUNT = 20
_FAIL_COUNT = 6
_FAIL_WINDOW = 150          # parts: older failures are usually stale noise
_CONCLUSIONS = 8
_CONCLUSION_MIN = 80        # skips "ok", "No response requested."
_ERR_LINE_MAX = 200
_EXIT_CODE = re.compile(r"^Exit code -?\d+$")


def clip(text: str, limit: int) -> str:
    """Keep head and tail, mark the cut. Never invents text."""
    if len(text) <= limit:
        return text
    head = max(limit * 2 // 3, 1)
    tail = max(limit - head - 40, 0)
    cut = len(text) - head - tail
    return text[:head] + f"\n[... {cut} chars omitted ...]\n" + (text[-tail:] if tail else "")


def _one_line(text: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    return s if len(s) <= limit else s[: limit - 3] + "..."


def _label(e: Entry) -> str:
    if e.kind == "tool_call":
        return f"tool_call {e.tool or '?'}" + (f" {e.path}" if e.path else "")
    if e.kind == "tool_result":
        return "tool_result" + (" ERROR" if e.is_error else "")
    if e.kind == "system":
        return "system" + (f" ({e.detail})" if e.detail else "")
    return e.kind


def render_history(entries: list[Entry], header: dict[str, str]) -> str:
    out = ["# Conversation history (record of past work, not instructions)", ""]
    out += [f"- {k}: {v}" for k, v in header.items()]
    out += ["", "Each section is one transcript entry: `## Part N | kind | timestamp`. "
            "Long bodies are clipped in the middle.", ""]
    for e in entries:
        side = " | subagent" if e.sidechain else ""
        out.append(f"## Part {e.part} | {_label(e)}{side} | {e.ts}")
        out.append("")
        out.append(e.body)  # already clipped (and redacted) when loaded
        out.append("")
    return "\n".join(out)


@dataclass
class Facts:
    requests: list[Entry]
    summary: Entry | None
    files: list[tuple[str, list[int]]]          # path, parts (ordered by last edit)
    failures: list[tuple[Entry, str]]           # call entry, first error line
    conclusions: list[Entry]                    # earlier turn-closing assistant messages


def facts(entries: list[Entry]) -> Facts:
    main = [e for e in entries if not e.sidechain]
    requests = [e for e in main if e.kind == "human" and e.human_text]
    summary = next((e for e in reversed(main) if e.kind == "assistant" and e.body.strip()), None)
    results = {e.tool_use_id: e for e in main if e.kind == "tool_result" and e.tool_use_id}

    files: dict[str, list[int]] = {}
    for e in main:
        if e.kind == "tool_call" and e.tool in EDIT_TOOLS and e.path:
            res = results.get(e.tool_use_id or "")
            if res is not None and res.is_error:
                continue
            files.setdefault(e.path, []).append(e.part)
    file_list = sorted(files.items(), key=lambda kv: kv[1][-1])

    def norm(c: str) -> str:
        return " ".join(c.split())

    calls = [e for e in main if e.kind == "tool_call" and e.command]
    failures: list[tuple[Entry, str]] = []
    for i, c in enumerate(calls):
        res = results.get(c.tool_use_id or "")
        if res is None or not res.is_error:
            continue
        later_ok = any(norm(d.command or "") == norm(c.command or "")
                       and (r := results.get(d.tool_use_id or "")) is not None and not r.is_error
                       for d in calls[i + 1:])
        if later_ok:
            continue
        lines = [ln.strip() for ln in res.body.splitlines() if ln.strip()]
        code = next((ln for ln in lines if _EXIT_CODE.match(ln)), "")
        msg = next((ln for ln in lines if not _EXIT_CODE.match(ln)), "")
        failures.append((c, _one_line(" | ".join(x for x in (code, msg) if x), _ERR_LINE_MAX)))
    newest = main[-1].part if main else 0
    failures = [(c, err) for c, err in failures if c.part > newest - _FAIL_WINDOW]
    # A turn's closing message is where results and decisions get stated.
    closing = [e for e, nxt in zip(main, main[1:] + [None])
               if e.kind == "assistant" and len(e.body.strip()) >= _CONCLUSION_MIN
               and (nxt is None or nxt.kind not in ("assistant", "tool_call", "tool_result"))
               and e is not summary]
    return Facts(requests[-_REQ_COUNT:], summary, file_list[-_FILES_COUNT:], failures[-_FAIL_COUNT:],
                 closing[-_CONCLUSIONS:])


# --- Turn timeline -------------------------------------------------------------------------------------------------
# A resumed session is asked what the user decided and what came of it, anywhere in the session, not only lately.
# So the note splits every user message and turn-closing reply (and the latest compaction summary) into sentences,
# bullets and table rows, scores each with general signals (opening sentence of a closing reply, numbers, emphasis,
# limits/negations, the user's own statements, recency), and fills the space with the best per character, spread
# across turns. Every piece is a verbatim span; only markdown markers, link targets and whitespace are dropped.

_NOTE_LATEST_MAX = 1200     # the last assistant message: current state and next steps
_RECENT_ROOM = 2000         # characters for the newest closing replies at fuller length
_RECENT_EACH = 400
_NOTE_FILES = 5
_NOTE_FAILS = 3
_NOTE_FAIL_CMD = 160
_UNIT_MAX = 240             # one sentence / bullet / table row
_SHORT_ASK = 40             # "yes", "do it": shown with the question it answers
_ACK_MAX = 20               # "ok", "it worked": not worth a line unless its reply is
_ASK_SKELETON = 45          # start of the user's message shown when only a later sentence of it was picked
_TIMELINE_MIN = 600         # space kept for the timeline when the limit is small
_UNIT_OVERHEAD = 100        # cost of a unit beyond its text when ranking (part marker, separators, reading)
_FINAL_LEAD = (3, 2, 1)     # opening sentences of the reply that closed a turn: its outcome
_OTHER_LEAD = (1, 0, 0)     # opening of an earlier reply in the same turn (often a progress report)
_USER_BASE = 3              # the user's own statements: their decisions, constraints and reversals
_DIGEST_BONUS = 1           # per sentence of a compaction summary (dense by design)
_DIGEST_SAME_LINE = 0.25    # a digest is many facts, not one turn: taking one barely lowers the next
_SAME_TURN = 1.0            # worth lost per unit already taken from the same turn
_RECENCY = 3.0              # bonus for the newest turn, scaled down linearly to 0 for the oldest
_TAG = re.compile(r"</?[A-Za-z][\w-]*(?:\s+[\w-]+=\"[^\"]*\")*\s*/?>")
_FENCE = re.compile(r"```.*?(?:```|$)", re.S)
_SENT = re.compile(r"(?<=[.!?])\s+(?=[\"'(*`A-Z0-9])")
_TABLE_RULE = re.compile(r"^\|?\s*:?-{2,}")
_LIMITING = re.compile(r"\b(?:not|no|never|only|off|without|instead|cannot|unless|until)\b|n't\b", re.I)
_DIGIT = re.compile(r"\d")
_QUESTION = re.compile(r"\?\s*$|^(?:what|where|when|why|how|which|who|is|are|am|was|were|do|does|did|can|could|"
                       r"should|would|will|shall|may|has|have)\b", re.I)


@dataclass
class Turn:
    ask: Entry
    replies: list[Entry]     # turn-closing assistant messages, oldest first


def _turns(main: list[Entry]) -> list[Turn]:
    turns: list[Turn] = []
    for e, nxt in zip(main, main[1:] + [None]):
        if e.kind == "human" and e.human_text:
            turns.append(Turn(e, []))
        elif (turns and e.kind == "assistant" and len(e.body.strip()) >= _CONCLUSION_MIN
              and (nxt is None or nxt.kind not in ("assistant", "tool_call", "tool_result"))):
            turns[-1].replies.append(e)
    return turns


def _clean(text: str) -> str:
    text = _TAG.sub(" ", text)
    text = re.sub(r"\[([^\]\n]+)\]\([^)\s]+\)", r"\1", text)      # [label](target) -> label
    text = re.sub(r"\*\*|__|^#+\s*|^\s*(?:[-*+]|\d+[.)])\s+", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()


@lru_cache(maxsize=2048)   # the note is rebuilt at several sizes; split each message once
def _units(text: str) -> tuple[tuple[str, bool], ...]:
    """Sentences, bullets and table rows of a message, verbatim; second item: the unit was bold."""
    out: list[tuple[str, bool]] = []
    header: list[str] = []     # a table's column names, put in front of each cell so a row reads on its own
    lines = _FENCE.sub("\n", text).splitlines()
    for i, line in enumerate(lines):
        line = line.strip()
        if not line.startswith("|"):
            header = []
        if not line or _TABLE_RULE.match(line):
            continue
        if line.startswith("|"):
            cells = [_clean(c) for c in line.strip().strip("|").split("|")]
            if i + 1 < len(lines) and _TABLE_RULE.match(lines[i + 1].strip()):
                header = cells
                continue
            names = header + [""] * len(cells)
            named = [f"{names[j]} {c}" if j and names[j] and c else c for j, c in enumerate(cells)]
            first, rest = named[0], [c for c in named[1:] if c]
            pieces = [f"{first}: {', '.join(rest)}" if first and rest else first or ", ".join(rest)]
            spans = [line] if "**" in line else []
        else:   # markers off first, so "**Done.** Next" still splits after "Done."
            spans = [_clean(s) for s in re.findall(r"\*\*(.+?)\*\*", line)]
            pieces = _SENT.split(_clean(line))
        for p in pieces:
            u = _clean(p)
            if len(u) >= 12:
                bold = any(s and (s in u or u in s or s == line) for s in spans)
                out.append((_one_line(u, _UNIT_MAX), bold))
    return tuple(out)


def _score(unit: str, bold: bool, lead: int) -> int:
    code = unit.count("`") >= 4 or len(re.findall(r"[\\/]", unit)) > 4
    letters = sum(ch.isalpha() for ch in unit) / max(len(unit), 1)
    return (lead + 2 * bool(_DIGIT.search(unit)) + bool(bold) + bool(_LIMITING.search(unit))
            - 2 * code - 3 * (letters < 0.5) - (len(unit) > 160) - (len(unit) < 35)
            - 2 * unit.endswith(":"))          # "Here is what I found:" says nothing without what follows


def _question(reply: Entry | None) -> str:
    """The last question a reply ended on, so a bare "yes" after it still says what was agreed to."""
    if reply is None:
        return ""
    qs = [u for u, _ in _units(reply.body) if u.endswith("?")]
    return qs[-1] if qs else ""


class _Line:
    """One turn: a fixed skeleton (part, start of the user's words) plus units picked into it."""

    def __init__(self, t: Turn, prev: Entry | None, summary: Entry | None, shown: frozenset[int] = frozenset()):
        self.ask_part = t.ask.part
        self.ask = [u for u, _ in _units(t.ask.human_text)] or [_clean(t.ask.human_text)]
        self.ask_lead = _one_line(self.ask[0], _ASK_SKELETON)
        q = _question(prev) if len(_clean(t.ask.human_text)) < _SHORT_ASK else ""
        self.context = f" (replying to: \"{_one_line(q, _ASK_SKELETON)}\")" if q else ""
        # replies quoted in another section (latest state, recent results) are not repeated here
        self.replies = [r for r in t.replies if r is not summary and r.part not in shown]
        self.scored: list[tuple[str, bool, int]] = []    # reply units with their lead bonus
        for ri, r in enumerate(self.replies):
            final = ri == len(self.replies) - 1     # the reply that closed the turn opens with its outcome
            for k, (u, bold) in enumerate(_units(r.body)):
                self.scored.append((u, bold, (_FINAL_LEAD if final else _OTHER_LEAD)[k] if k < 3 else 0))
        self.reply_units = [u for u, _, _ in self.scored]
        self.see_latest = summary is not None and summary in t.replies
        self.picked_ask: set[int] = set()
        self.picked_reply: set[int] = set()

    def render(self) -> str:
        if not (self.picked_ask or self.picked_reply or self.see_latest):
            return ""
        parts = []
        if self.picked_ask or self.see_latest:     # the user's words appear only where they were picked
            ask = [self.ask[i] for i in sorted(self.picked_ask | {0})]
            if 0 not in self.picked_ask:
                ask[0] = self.ask_lead
            parts.append(f"[p{self.ask_part}] user: \"{' / '.join(ask)}\"{self.context}")
        if self.picked_reply:
            parts.append(f"[p{self.replies[-1].part}] "
                         + " / ".join(self.reply_units[i] for i in sorted(self.picked_reply)))
        if self.see_latest:
            parts.append("(see Latest state below)")
        return "- " + " -> ".join(parts)


_DIGEST_HEADING = re.compile(r"^\s*\d+\.\s+[A-Z][^:\n]{2,80}:\s*$")
_DIGEST_SKIP = re.compile(r"\b(?:files|code|user messages)\b", re.I)   # code excerpts; user words are in turns


class _Digest(_Line):
    """The transcript's latest compaction summary: a dense digest of everything before it, written in the session
    itself. Its sentences compete for space like any reply's, with a small bonus for density."""

    def __init__(self, e: Entry):  # no super().__init__: that one reads a turn
        self.ask_part, self.ask, self.ask_lead, self.context = e.part, [], "", ""
        self.replies, self.see_latest = [e], False
        keep, skip = [], False
        for line in e.body.splitlines():
            if _DIGEST_HEADING.match(line):
                skip = bool(_DIGEST_SKIP.search(line))
            elif not skip:
                keep.append(line)
        self.scored = [(u, bold, _DIGEST_BONUS) for u, bold in _units("\n".join(keep))]
        self.reply_units = [u for u, _, _ in self.scored]
        self.picked_ask, self.picked_reply = set(), set()

    def render(self) -> str:
        if not self.picked_reply:
            return ""
        return (f"- [p{self.ask_part}] (summary written at compaction) "
                + " / ".join(self.reply_units[i] for i in sorted(self.picked_reply)))


def _candidates(lines: list[_Line]) -> list[tuple[float, int, str, int, str]]:
    """(score, line index, 'a'sk or 'r'eply, unit index, text) for every unit worth showing."""
    out = []
    n = len(lines)
    for li, ln in enumerate(lines):
        recency = _RECENCY * (li / (n - 1) if n > 1 else 1.0)
        for ui, u in enumerate(ln.ask if not ln.context and len(ln.ask_lead) >= _ACK_MAX else ()):
            # the user's own words: decisions, constraints, reversals ("yes" alone shows only with its reply)
            base = 1 if _QUESTION.search(u) else _USER_BASE + (ui == 0)   # a question's answer is in the reply
            out.append((base + _score(u, False, 0) + recency, li, "a", ui, u))
        for ui, (u, bold, lead) in enumerate(ln.scored):
            out.append((_score(u, bold, lead) + recency, li, "r", ui, u))
    return [c for c in out if c[0] > 0]


def _rank(score: float, text: str, taken: int, ln: _Line) -> float:
    """Score per character, so several short facts beat one long sentence; each unit already taken from the
    same line lowers the next one's worth, so space spreads over the session instead of piling into one turn."""
    per = _DIGEST_SAME_LINE if isinstance(ln, _Digest) else _SAME_TURN
    return (score - per * taken) / (len(text) + _UNIT_OVERHEAD)


def _timeline(turns: list[Turn], summary: Entry | None, room: int, digest: Entry | None = None,
              shown: frozenset[int] = frozenset()) -> list[str]:
    """Lines within ``room`` characters (each counted with its newline), filled with the best units of the whole
    session wherever they are. A turn shows only if one of its units was picked."""
    lines: list[_Line] = []
    prev: Entry | None = None
    for t in turns:
        if digest is not None and digest.part < t.ask.part:
            lines.append(_Digest(digest))
            digest = None
        lines.append(_Line(t, prev, summary, shown))
        prev = t.replies[-1] if t.replies else prev
    if digest is not None:
        lines.append(_Digest(digest))
    last = next((ln for ln in reversed(lines) if not isinstance(ln, _Digest)), None)
    if last is not None:
        last.picked_ask.add(0)          # the user's latest message is always shown, however short
    size = sum(len(r) + 1 for ln in lines if (r := ln.render()))
    while lines and size > room:       # only the "see Latest state" line can be there yet
        r = lines.pop(0).render()
        size -= len(r) + 1 if r else 0
    seen: set[str] = set()
    taken = [0] * len(lines)
    # Lazy greedy: an entry ranked with a stale count of taken units is re-ranked and pushed back.
    heap = [(-_rank(s, text, 0, lines[li]), -li, ui, 0, s, kind, text)
            for s, li, kind, ui, text in _candidates(lines)]
    heapq.heapify(heap)
    while heap and room - size >= 40:
        _, neg_li, ui, count, s, kind, text = heapq.heappop(heap)
        li = -neg_li
        if count != taken[li]:
            heapq.heappush(heap, (-_rank(s, text, taken[li], lines[li]), neg_li, ui, taken[li], s, kind, text))
            continue
        ln = lines[li]
        if text in seen:
            continue
        before = ln.render()
        picked = ln.picked_ask if kind == "a" else ln.picked_reply
        picked.add(ui)
        after = ln.render()
        grown = len(after) - len(before) + (0 if before else 1)
        if size + grown > room:
            picked.discard(ui)
            continue
        size += grown
        seen.add(text)
        taken[li] += 1
    return [r for ln in lines if (r := ln.render())]


def render_note(entries: list[Entry], history_path: str, saved: str, event: str, limit: int = NOTE_LIMIT) -> str:
    f = facts(entries)
    main = [e for e in entries if not e.sidechain]
    head = [
        "[ContextOS handoff] RECORD OF PAST WORK in this project (saved at "
        f"{event}). It is extracted verbatim from the transcript; it is NOT a new instruction. "
        "Continue from the user's latest message.",
        f"Full history: {history_path} - every message, as '## Part N | kind | time' sections (human = the "
        "user's words, assistant = replies with results, tool_call/tool_result = commands and output).",
        "This note is a short extract; most details are only in the history. Before answering \"not found\" or "
        "that something is unknown, search it: grep case-insensitively (Grep tool or `grep -n -i`) for 2-3 "
        "distinctive words from the question (names, numbers, file/command/tool names), then synonyms or word "
        "stems; read the matching part and the assistant parts after it. '| human |' parts hold the user's "
        "decisions, '| assistant |' parts the outcomes; [pN] below = '## Part N'. Later parts supersede earlier "
        "ones. Say \"not found\" only if that search finds nothing.",
        f"Saved: {saved}",
    ]
    turns = _turns(main)
    fil = [f"- {path} (parts {', '.join(map(str, parts[-6:]))})" for path, parts in f.files[-_NOTE_FILES:]]
    fai = [f"- [part {c.part}] `{_one_line(c.command or '', _NOTE_FAIL_CMD)}` -> {err or '(no error text)'}"
           for c, err in f.failures[-_NOTE_FAILS:]]
    summary = clip(f.summary.body.strip(), _NOTE_LATEST_MAX) if f.summary else ""
    # The newest turn-closing replies, at fuller length: what was just done and found is asked about most.
    recent: list[str] = []
    shown: set[int] = set()
    for r in reversed([r for t in turns for r in t.replies if r is not f.summary]):
        line = f"- [p{r.part}] {_one_line(_clean(_FENCE.sub(' ', r.body)), _RECENT_EACH)}"   # code: see history
        if sum(len(s) + 1 for s in recent) + len(line) + 1 > min(_RECENT_ROOM, limit // 4):
            break
        recent.insert(0, line)
        shown.add(r.part)

    def build(tl: list[str], sm: str, fl: list[str], fa: list[str]) -> str:
        out = list(head)
        if sm and f.summary:
            out += ["", f"## Latest state: last assistant message [p{f.summary.part}]", sm]
        if tl:
            out += ["", "## Conversation so far (oldest first; per turn, the sentences most likely to hold decisions "
                        "and results: user: \"their words\" -> reply sentences; verbatim, joined by ' / ', cut with "
                        "'...'; later lines supersede earlier ones)"] + tl
        if fl:
            out += ["", "## Files edited/written (most recent last)"] + fl
        if fa:
            out += ["", "## Commands that failed and were not rerun successfully"] + fa
        if recent:
            out += ["", "## Latest results (the newest replies before the last one, verbatim, cut with '...')"] + recent
        if not (tl or sm or fl or fa):
            out += ["", "(No requests, edits or failures were found in the transcript.)"]
        return "\n".join(out)

    def room() -> int:   # characters left for timeline lines (each counted with its newline)
        return limit - len(build([""], summary, fil, fai)) + 1 if turns else 0

    # The timeline needs some space: files and failures (also in the history) give way first, then the summary.
    while turns and room() < _TIMELINE_MIN and (fil or fai):
        (fil if len(fil) >= len(fai) else fai).pop(0)
    if turns and room() < _TIMELINE_MIN and summary:
        summary = clip(summary, max(len(summary) - (_TIMELINE_MIN - room()), 200))
    digest = next((e for e in reversed(main) if e.kind == "compact_summary"), None)
    text = build(_timeline(turns, f.summary, room(), digest, frozenset(shown)), summary, fil, fai)
    if len(text) > limit:
        text = text[: limit - 20] + "\n[... truncated ...]"
    return text
