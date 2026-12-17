"""Rule-based item extraction (tier 'extracted'). Deterministic, local-only."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass

from .segment import Unit, segment, split_sentences

EXTRACTOR_VERSION = "extract-v1"

_F = re.IGNORECASE | re.ASCII


@dataclass(frozen=True)
class RecordRow:
    id: int
    project_id: int
    session_id: int | None
    kind: str
    role: str | None
    tool: str | None
    path: str | None
    source_seq: int | None
    occurred_at: int
    body_redacted: str
    redacted_hash: str
    upstream_meta: str | None = None


@dataclass(frozen=True)
class ItemCandidate:
    kind: str
    title: str
    body: str
    confidence: float
    rule_id: str
    span_start: int | None
    span_end: int | None


DECISION_PHRASE = re.compile(r"\b(?:we(?:'ll| will)? (?:decided|agreed)|decided to|decision:|let'?s (?:use|go with)|going with|we(?:'ll| will) use|switch(?:ed|ing)? to|chose|settled on|agreed on)\b", _F)
ISSUE_PHRASE = re.compile(r"\b(?:error|exception|fail(?:ed|ing|s)|bug|crash(?:es|ed)?|broken|regression)\b", _F)
ISSUE_NEGATION = re.compile(r"\b(?:no|0|zero|without)\s+(?:errors?|failures?|exceptions?)\b", _F)
RESOLVE_PHRASE = re.compile(r"\b(?:fixed|resolved|now (?:passes|works|passing)|all tests pass(?:ed|ing)?|tests? (?:now )?pass(?:ed|ing)?|works now|workaround (?:applied|works))\b", _F)
IMPL_PHRASE = re.compile(r"\b(?:implemented|added|refactored|created|wired up|renamed|removed)\b", _F)
CONSTRAINT_PHRASE = re.compile(r"\b(?:must not|must|never|do not|don'?t|cannot|can'?t|no network|only use|always|required to|has to)\b", _F)
FACT_PHRASE = re.compile(r"\b(?:defaults? to|runs? on port|listens? on|is located (?:in|at)|requires node|version \d+(?:\.\d+)*)\b", _F)
_NOT_A_PACKAGE = frozenset("a an and anything from it or other that the this to".split())
INSTALL = re.compile(r"\b(?:npm|pnpm|yarn|bun)\s+(?:install|i|add)\s+(?:-\S+\s+)*([@\w][\w@/.\-]*)|\bpip3?\s+install\s+(?:-\S+\s+)*([\w][\w.\-]*)|\bcargo\s+add\s+(?:-\S+\s+)*([\w][\w\-]*)", _F)
# F6 (kept part): positive evidence for human constraints. Issue/implementation/decision/fact evidence
# patterns were measured and rejected (added FPs, no TPs); see data/private/fix_log.md.
CONSTRAINT_EVIDENCE = re.compile(r"(?:^|[;:,]\s*|\band\s+)(?:do not|don'?t|never|must(?: not)?|avoid|prefer\b.+\bover\b)\b", _F)
QA = re.compile(r"^\s*Q:\s*(.+?)\s*->\s*A:\s*(.+)\Z", _F | re.DOTALL)
_WS = re.compile(r"\s+")
_EDIT_TOOL = re.compile(r"^(?:Edit|Write|MultiEdit|NotebookEdit)\Z", re.ASCII)
_PKG_JSON = re.compile(r"(?:^|[\\/])package\.json\Z")


def clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "\u2026"


def one_line(s: str) -> str:
    return _WS.sub(" ", s).strip()


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


_NON_WORD = re.compile(r"[\W_]+")


def dedupe_key(kind: str, title: str) -> str:
    """Normalised title: lowercase with markdown and punctuation stripped."""
    return sha256(kind + "\n" + _NON_WORD.sub(" ", title.lower()).strip())


@dataclass(frozen=True)
class _Sentence:
    text: str
    start: int
    end: int
    lead_in: str | None = None
    first: bool = False  # first retained sentence of its unit


Pool = list[_Sentence]


def _first_match(pool: Pool, rx: re.Pattern[str], guard: re.Pattern[str] | None = None) -> _Sentence | None:
    for s in pool:
        if rx.search(s.text) and not (guard and guard.search(s.text)):
            return s
    return None


# Section-label / bold-lead-in vocabulary (generic report-structure words), checked in this order.
_LABEL_KINDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("issue", re.compile(r"\b(?:wrong|gaps?|problems?|issues?|conflicts?|risks?|caveats?|missing|"
                        r"not (?:yet )?(?:verified|tested|checked)|limitations?|broken|unresolved|blockers?)\b", _F)),
    ("decision", re.compile(r"\b(?:decisions?|decided|deviations?|picked|chose|chosen|defaults?)\b", _F)),
    ("implementation", re.compile(r"\b(?:verified by me|reported|built|done|implemented|added|completed)\b", _F)),
    ("fact", re.compile(r"\b(?:findings?|confirmed|setup|environment|notes?)\b", _F)),
)
_CONSTRAINT_LABEL = re.compile(r"\b(?:constraints?|requirements?|rules)\b", _F)


def label_kind(text: str | None, human: bool) -> str | None:
    if not text:
        return None
    for kind, rx in _LABEL_KINDS:
        if rx.search(text):
            return kind
    if human and _CONSTRAINT_LABEL.search(text):
        return "constraint"
    return None


def unit_kind(u: Unit, human: bool) -> str | None:
    """Kind from the section label in effect, else from the unit's own bold lead-in."""
    return label_kind(u.label, human) or label_kind(u.lead_in, human)


def is_resolution(kind: str, body_redacted: str) -> bool:
    if kind in ("toolerr", "edit", "system"):
        return False
    return RESOLVE_PHRASE.search(body_redacted[:4000]) is not None


def resolving_segments(kind: str, body: str) -> list[str]:
    """Segments (sentences, or lines for tool output) that themselves state a resolution."""
    if not is_resolution(kind, body):
        return []
    if kind in ("prompt", "assistant"):
        cand = [t for u in segment(body[:4000]) for t in split_sentences(u.all_text)]
    else:
        cand = [one_line(ln) for ln in body[:4000].splitlines()]
    return [t for t in cand if RESOLVE_PHRASE.search(t)]


def _first_line(body: str) -> str:
    return next((ln for ln in body.split("\n") if ln.strip()), body)


# Defensive copy of the ingest origin markers (design 08 F1): agent/harness text that must never be read as
# something the human said, even when ingest has not tagged it.
_AGENT_MARKER = re.compile(
    r"\s*(?:<agent-message|<teammate-message|<cross-session-message|<inter-session|<task-notification|"
    r"<system-reminder|<command-|<local-command|\[SYSTEM NOTIFICATION|Caveat:|"
    r"\[(?:inter-session|cross-session|agent|teammate) message|\[message from (?:session|agent|teammate))", _F)
_REMINDER_BLOCK = re.compile(r"\s*<system-reminder>.*?</system-reminder>", re.DOTALL)
_MIN_HUMAN_CHARS = 20
_HUMAN_ORIGINS = (None, "", "human")


def _meta(rec: RecordRow) -> dict:
    if not rec.upstream_meta:
        return {}
    try:
        m = json.loads(rec.upstream_meta)
    except (TypeError, ValueError):
        return {}
    return m if isinstance(m, dict) else {}


def _human_offset(body: str) -> int | None:
    """Start of human text inside a prompt body, or None when the body is agent/harness text."""
    pos = 0
    while (m := _REMINDER_BLOCK.match(body, pos)) is not None:
        pos = m.end()
    if pos:
        tail = body[pos:]
        if len(_WS.sub("", tail)) < _MIN_HUMAN_CHARS or _AGENT_MARKER.match(tail):
            return None
        return pos
    return None if _AGENT_MARKER.match(body) else 0


def _text_role(rec: RecordRow) -> tuple[str | None, int]:
    """('human'|'assistant'|None, offset): who authored the text we may run textual rules on."""
    if rec.kind == "system" or rec.role == "system":
        return None, 0
    meta = _meta(rec)
    if meta.get("isSidechain") or meta.get("subagent"):
        return None, 0
    if rec.kind == "assistant":
        return "assistant", 0
    if rec.kind == "prompt":
        if meta.get("origin") not in _HUMAN_ORIGINS:
            return None, 0
        off = _human_offset(rec.body_redacted)
        if off is None:
            return None, 0
        off = max(off, meta.get("text_offset") or 0) if isinstance(meta.get("text_offset"), int) else off
        return "human", min(off, len(rec.body_redacted))
    return None, 0


TITLE_MAX = 200


def _unit_item(kind: str, u: Unit, sent: str, conf: float, rule_id: str, off: int) -> ItemCandidate:
    """Title = lead-in + sentence (<= 200 chars, no markdown); body = the rest of the unit, never the title."""
    title = one_line(f"{u.lead_in}: {sent}" if u.lead_in else sent)
    if len(title) <= TITLE_MAX:
        body = " ".join(t for t in u.sentences if t != sent)
    else:
        body = " ".join(u.sentences)  # the title was clipped: keep the full text so nothing is lost
    return ItemCandidate(kind, clip(title, TITLE_MAX), clip(body, 2000), conf, rule_id, u.start + off, u.end + off)


MAX_ITEMS_PER_RECORD = 8


def _sentence_kind(t: str, who: str) -> str | None:
    """Exactly one kind per sentence: constraint (human) > issue > implementation > decision > fact."""
    if who == "human" and (CONSTRAINT_PHRASE.search(t) or CONSTRAINT_EVIDENCE.search(t)):
        return "constraint"
    if who == "assistant":
        if ISSUE_PHRASE.search(t) and not ISSUE_NEGATION.search(t) and not RESOLVE_PHRASE.search(t):
            return "issue"
        if IMPL_PHRASE.search(t):
            return "implementation"
    if DECISION_PHRASE.search(t):
        return "decision"
    if FACT_PHRASE.search(t):
        return "fact"
    return None


def _error_title(body: str) -> str:
    """The first line that says what went wrong; "Exit code 1" alone does not."""
    for line in body.split("\n"):
        text = one_line(line)
        if text and not re.fullmatch(r"exit code:? \d+", text, re.IGNORECASE):
            return text
    return "tool error"


def _text_items(units: list[Unit], who: str, off: int) -> list[ItemCandidate]:
    out: list[ItemCandidate] = []
    seen: set[str] = set()

    def add(c: ItemCandidate) -> None:
        key = dedupe_key(c.kind, c.title)
        if key not in seen and len(out) < MAX_ITEMS_PER_RECORD:
            seen.add(key)
            out.append(c)

    human = who == "human"
    for u in units:
        if not u.sentences:
            continue
        kind = unit_kind(u, human)
        if kind is not None and (kind != "constraint" or human):
            first = u.sentences[0]
            add(_unit_item(kind, u, first, 0.7, f"ext.{kind}.label", off))
            continue
        for t in u.sentences:
            k = _sentence_kind(t, who)
            if k:
                conf = {"decision": 0.75 if human else 0.6, "issue": 0.6, "implementation": 0.6,
                        "constraint": 0.65, "fact": 0.5}[k]
                rid = "ext.constraint.user" if k == "constraint" else f"ext.{k}.phrase"
                add(_unit_item(k, u, t, conf, rid, off))
    return out


def extract_candidates(rec: RecordRow) -> list[ItemCandidate]:
    if rec.kind == "system" or rec.role == "system":
        return []
    who, off = _text_role(rec)
    body = rec.body_redacted[off:] if who else rec.body_redacted
    out: list[ItemCandidate] = []
    if who:
        out.extend(_text_items(segment(body), who, off))

    qa = QA.search(body)
    if qa:
        out = [c for c in out if c.kind != "decision"]
        out.append(ItemCandidate("decision", clip(one_line(f"{qa.group(1)} -> {qa.group(2)}"), 300), clip(body, 2000),
                                 0.9, "ext.decision.qa", 0, len(body)))
    elif rec.kind == "decision":
        out.append(ItemCandidate("decision", clip(one_line(_first_line(body)) or "decision", 300), clip(body, 2000),
                                 0.8, "ext.decision.kind", 0, len(body)))

    if rec.kind == "toolerr":
        out.append(ItemCandidate("issue", clip(_error_title(body), 300), clip(body, 2000),
                                 0.85, "ext.issue.toolerr", 0, min(len(body), 2000)))

    if (rec.kind == "edit" or (rec.tool and _EDIT_TOOL.search(rec.tool))) and rec.path:
        out.append(ItemCandidate("implementation", clip(f"Edited {rec.path}", 300), clip(body, 500), 0.85,
                                 "ext.impl.edit", 0, min(len(body), 500)))

    # dependency
    if rec.kind in ("cmd", "tool_call"):
        m = INSTALL.search(body)
        pkg = m and (m.group(1) or m.group(2) or m.group(3))
        # "npm install or ..." in an echoed sentence is prose, not a package.
        if pkg and pkg.lower() not in _NOT_A_PACKAGE:
            out.append(ItemCandidate("dependency", clip(f"Dependency: {pkg}", 300), clip(one_line(body), 500), 0.85,
                                     "ext.dep.install", m.start(), m.end()))
    elif rec.path and _PKG_JSON.search(rec.path) and rec.kind == "edit":
        out.append(ItemCandidate("dependency", "Dependency manifest changed: package.json", "", 0.6,
                                 "ext.dep.manifest", 0, 0))

    return out


_STOP = frozenset(["error", "errors", "failed", "fixed", "with", "that", "this", "from", "have", "test", "tests",
                   "resolved", "passes", "passing", "works", "again", "there", "when", "then", "into", "were",
                   "been", "issue"])
_TOKEN = re.compile(r"[a-z0-9_]{4,}")


def _tokens(s: str) -> set[str]:
    return {t for t in _TOKEN.findall(s.lower()) if t not in _STOP}


@dataclass
class ExtractStats:
    items_new: int = 0
    items_seen: int = 0
    resolved: int = 0


_UPSERT = """INSERT INTO item(project_id,kind,tier,status,title,body,dedupe_key,confidence,primary_record_id,session_id,
       rule_id,generator,generator_version,first_seen_at,last_seen_at,created_at,updated_at)
     VALUES (?,?,'extracted','open',?,?,?,?,?,?,?,NULL,?,?,?,?,?)
     ON CONFLICT(project_id,kind,dedupe_key) DO UPDATE SET
       first_seen_at = min(first_seen_at, excluded.first_seen_at),
       last_seen_at  = max(last_seen_at, excluded.last_seen_at),
       updated_at    = excluded.updated_at
     RETURNING id, primary_record_id"""


def extract_and_store(db: sqlite3.Connection, rec: RecordRow, now: int, stats: ExtractStats) -> None:
    """Persist candidates (UPSERT on dedupe key) with evidence, then apply issue-resolution heuristics."""
    for c in extract_candidates(rec):
        row = db.execute(_UPSERT, (
            rec.project_id, c.kind, c.title, c.body, dedupe_key(c.kind, c.title), c.confidence, rec.id,
            rec.session_id, c.rule_id, EXTRACTOR_VERSION, rec.occurred_at, rec.occurred_at, now, now)).fetchall()[0]
        is_primary = row["primary_record_id"] == rec.id
        if is_primary:
            stats.items_new += 1
        else:
            stats.items_seen += 1
        end = max(c.span_start, c.span_end) if c.span_start is not None and c.span_end is not None else None
        db.execute("INSERT OR IGNORE INTO item_evidence(item_id,record_id,role,span_start,span_end) VALUES (?,?,?,?,?)",
                   (row["id"], rec.id, "primary" if is_primary else "support", c.span_start, end))
    if rec.session_id is not None:
        segs = resolving_segments(rec.kind, rec.body_redacted)
        if segs:
            _resolve_issues(db, rec, now, stats, segs)


MIN_SHARED_TOKENS = 2


def _resolve_issues(db: sqlite3.Connection, rec: RecordRow, now: int, stats: ExtractStats, segs: list[str]) -> None:
    """A resolving segment closes an open same-session issue only when they share >= 2 content tokens."""
    open_items = db.execute(
        """SELECT id, title, body FROM item WHERE project_id=? AND session_id=? AND kind='issue' AND status='open'
             AND first_seen_at <= ? AND primary_record_id <> ? ORDER BY first_seen_at DESC, id DESC""",
        (rec.project_id, rec.session_id, rec.occurred_at, rec.id)).fetchall()
    if not open_items:
        return
    item_tokens = {it["id"]: _tokens(it["title"] + " " + it["body"]) for it in open_items}
    done: set[int] = set()
    for seg in segs:
        st = _tokens(seg)
        for it in open_items:
            if it["id"] in done or len(item_tokens[it["id"]] & st) < MIN_SHARED_TOKENS:
                continue
            done.add(it["id"])
            db.execute("UPDATE item SET status='resolved', updated_at=? WHERE id=? AND status='open'", (now, it["id"]))
            db.execute(
                """INSERT OR IGNORE INTO relation(project_id,src_type,src_id,dst_type,dst_id,type,tier,confidence,rule_id,created_at)
                   VALUES (?,'record',?,'item',?,'resolves','extracted',0.7,'ext.resolve.same_session',?)""",
                (rec.project_id, rec.id, it["id"], now))
            db.execute("INSERT OR IGNORE INTO item_evidence(item_id,record_id,role) VALUES (?,?,'support')",
                       (it["id"], rec.id))
            stats.resolved += 1
