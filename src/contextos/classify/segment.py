"""Markdown-aware segmentation of record text into units (bullet / paragraph) and sentences.

Pure structural logic, no vocabulary about content. A *unit* is a bullet together with its continuation
lines, or a prose paragraph. Code fences, table rows, headings and label lines are not units; headings and
labels are remembered as the *section label* in effect for the units that follow.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_CHARS = 20000
MAX_UNITS = 200

_BULLET = re.compile(r"^(\s*)(?:[-*+•]|\d{1,3}[.)])\s+(.*)$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_TABLE = re.compile(r"^\s*\|")
_LEAD = re.compile(r"^(?:\*\*|__)\s*([^*_\n]{1,80}?)\s*(?:\*\*|__)\s*[:.\-–—]?\s*(.*)$", re.DOTALL)
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_EMPH = re.compile(r"\*\*|__|`")
_WS = re.compile(r"\s+")
_QUOTE = re.compile(r"^\s*>\s?")
_SPLIT = re.compile(r"[.!?]+[\"')\]]*\s+(?=[A-Z(])")
_ABBREV = re.compile(r"(?:\b(?:e\.g|i\.e|etc|vs|cf|approx|no|fig|st|mr|mrs|dr)|(?<![A-Za-z])[A-Za-z])\.\Z", re.IGNORECASE)
_CHATTER = re.compile(
    r"^(?:I'm|I am|I'll|I will|I haven't|I have not|Let me|Now I|Next,? I|Now let|Checking|Looking|Running|Reading)\b",
    re.IGNORECASE)

MIN_CHARS = 25
MIN_WORDS = 5


@dataclass
class Unit:
    start: int
    end: int
    bullet: bool
    label: str | None = None          # section label in effect (cleaned), if any
    lead_in: str | None = None        # bold topic at the start of the unit
    sentences: list[str] = field(default_factory=list)  # cleaned, fragment-filtered sentences
    all_text: str = ""                # cleaned unit text including the lead-in removed


def clean(s: str) -> str:
    """Strip markdown emphasis, backticks and links; collapse whitespace."""
    s = _LINK.sub(r"\1", s)
    s = _EMPH.sub("", s)
    return _WS.sub(" ", s).strip()


def split_sentences(text: str) -> list[str]:
    """Split only at [.!?] + whitespace + uppercase letter or '('; never inside file names, versions, e.g."""
    out: list[str] = []
    pos = 0
    for m in _SPLIT.finditer(text):
        if text[m.start()] == "." and _ABBREV.search(text[pos:m.start() + 1]):
            continue
        out.append(text[pos:m.end()].strip())
        pos = m.end()
    tail = text[pos:].strip()
    if tail:
        out.append(tail)
    return out


def keep_sentence(s: str) -> bool:
    """Fragment filter: too short, too few words, a question, or first-person progress chatter."""
    if len(s) < MIN_CHARS or len(s.split()) < MIN_WORDS:
        return False
    if s.rstrip().endswith("?"):
        return False
    return _CHATTER.match(s) is None


def _is_label(raw: str) -> bool:
    t = raw.strip()
    if not t:
        return False
    if t.endswith(":") and len(t) <= 120:
        return True
    m = _LEAD.match(t)
    return bool(m and not m.group(2).strip())


def _label_text(raw: str) -> str:
    return clean(raw).rstrip(":.").strip()


def segment(body: str) -> list[Unit]:
    """Split body into units with labels, lead-ins and filtered sentences."""
    body = body[:MAX_CHARS]
    units: list[Unit] = []
    cur: Unit | None = None
    cur_lines: list[str] = []
    label: str | None = None
    label_fresh = False  # the next prose paragraph consumes the label once
    in_fence = False
    pos = 0

    def flush() -> None:
        nonlocal cur, cur_lines
        if cur is not None:
            text = clean(" ".join(cur_lines))
            lead = _LEAD.match(" ".join(cur_lines).strip())
            if lead and lead.group(2).strip():
                cur.lead_in = clean(lead.group(1)).rstrip(".:").strip() or None
                text = clean(lead.group(2))
            cur.all_text = text
            sents = split_sentences(text)  # a lead-in counts toward the first sentence's length
            cur.sentences = [x for i, x in enumerate(sents)
                             if keep_sentence(f"{cur.lead_in}: {x}" if (i == 0 and cur.lead_in) else x)]
            units.append(cur)
        cur, cur_lines = None, []

    for raw_line in body.splitlines(keepends=True):
        start, pos = pos, pos + len(raw_line)
        line = raw_line.rstrip("\r\n")
        if _FENCE.match(line):
            flush()
            in_fence = not in_fence
            continue
        if in_fence or _TABLE.match(line):
            if _TABLE.match(line):
                flush()
            continue
        if not line.strip():
            flush()
            continue
        h = _HEADING.match(line)
        if h:
            flush()
            label, label_fresh = clean(h.group(1)).rstrip(":.") or None, True
            continue
        line = _QUOTE.sub("", line)
        b = _BULLET.match(line)
        content = b.group(2) if b else line
        if _is_label(content):
            flush()
            label, label_fresh = _label_text(content) or None, True
            continue
        if b or cur is None:
            flush()
            unit_label = label if (b or label_fresh) else None
            label_fresh = False
            cur = Unit(start, pos, bool(b), unit_label)
            cur_lines = [content.strip()]
        else:
            cur.end = pos
            cur_lines.append(line.strip())
        if len(units) >= MAX_UNITS:
            break
    flush()
    return units


def sentences(body: str) -> list[tuple[Unit, str]]:
    """Flat (unit, sentence) list in document order."""
    return [(u, s) for u in segment(body) for s in u.sentences]
