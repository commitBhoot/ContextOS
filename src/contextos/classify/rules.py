"""Deterministic, local-only multi-label rule classifier. Rules are data (see RULES).

A rule fires when ALL of its specified signals match (kinds, roles, tool, path, body).
Per category, fired rule weights combine with noisy-OR (capped); rule_id is the strongest rule.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

CLASSIFIER_VERSION = "rules-v1"

CATEGORIES = (
    "architecture", "development", "debugging", "research", "planning", "decisions", "testing", "general",
)

MIN_CONFIDENCE = 0.5
MAX_LABELS = 3
BODY_SCAN_LIMIT = 4000

# JS regexes are ASCII-oriented for \w/\b; re.ASCII keeps that behaviour. \Z == JS `$` (no multiline).
_F = re.IGNORECASE | re.ASCII


def _rx(pattern: str, flags: int = _F) -> re.Pattern[str]:
    return re.compile(pattern, flags)


@dataclass(frozen=True)
class ClassifiableRecord:
    kind: str
    body_redacted: str
    role: str | None = None
    tool: str | None = None
    path: str | None = None


@dataclass(frozen=True)
class Rule:
    id: str
    category: str
    weight: float
    kinds: tuple[str, ...] | None = None
    roles: tuple[str, ...] | None = None
    tool: re.Pattern[str] | None = None
    path: re.Pattern[str] | None = None
    body: re.Pattern[str] | None = None


@dataclass(frozen=True)
class Classification:
    category: str
    confidence: float
    rule_id: str


_TEST_PATH = _rx(r"(?:[.\-_](?:test|spec)\.[a-z]+\Z)|(?:(?:^|[\\/])(?:tests?|__tests__)[\\/])")

RULES: list[Rule] = [
    # debugging
    Rule("dbg.toolerr", "debugging", 0.9, kinds=("toolerr",)),
    Rule("dbg.error-text", "debugging", 0.7,
         body=_rx(r"\b(?:error|exception|stack ?trace|traceback|ENOENT|EACCES|TypeError|ReferenceError|segfault|panic|crash(?:ed|es)?|failed with|exit code [1-9])\b")),
    Rule("dbg.bug-words", "debugging", 0.6,
         body=_rx(r"\b(?:bug|regression|root cause|debugg?(?:ing)?|repro(?:duce)?|broken|workaround)\b")),
    Rule("dbg.fixed", "debugging", 0.55, body=_rx(r"\b(?:fixed|resolved)\b")),
    # testing
    Rule("test.cmd", "testing", 0.9, kinds=("cmd", "tool_call"),
         body=_rx(r"\b(?:node --test|npm (?:run )?test|npx (?:jest|vitest)|jest|vitest|pytest|mocha|cargo test|go test)\b")),
    Rule("test.path", "testing", 0.85, path=_TEST_PATH),
    Rule("test.words", "testing", 0.65,
         body=_rx(r"\b(?:unit tests?|integration tests?|test suite|test coverage|assert(?:ion)?s?|fixtures?|mock(?:s|ed)?|tests? (?:pass|fail)(?:ed|ing|es)?|failing tests?|all tests)\b")),
    # architecture
    Rule("arch.path", "architecture", 0.8,
         path=_rx(r"(?:^|[\\/])(?:docs[\\/]design|architecture|adr[\\/])|schema\.sql\Z|ARCHITECTURE")),
    Rule("arch.words", "architecture", 0.65,
         body=_rx(r"\b(?:architecture|architectural|schema|data model|module boundar(?:y|ies)|component diagram|layering|pipeline|abstraction|interface contract|design (?:doc|pattern)|trade-?offs?)\b")),
    # decisions
    Rule("dec.kind", "decisions", 0.95, kinds=("decision",)),
    Rule("dec.qa", "decisions", 0.95, body=_rx(r"^\s*Q:\s.+->\s*A:", _F | re.DOTALL)),
    Rule("dec.phrase", "decisions", 0.7,
         body=_rx(r"\b(?:we(?:'ll| will)? (?:decided|agreed)|decided to|decision:|let'?s (?:use|go with)|going with|we(?:'ll| will) use|switch(?:ed|ing)? to|instead of|rather than|chose|settled on|agreed on)\b")),
    # planning
    Rule("plan.tool", "planning", 0.9, tool=_rx(r"^(?:TodoWrite|ExitPlanMode|EnterPlanMode|TaskCreate)\Z", re.ASCII)),
    Rule("plan.path", "planning", 0.8, path=_rx(r"(?:^|[\\/])(?:TODO|ROADMAP|PLAN)[^\\/]*\Z")),
    Rule("plan.words", "planning", 0.6,
         body=_rx(r"\b(?:plan|roadmap|milestones?|next steps?|todo|to-do|backlog|prioriti[sz]e|phase \d|sprint|timeline|breakdown|schedule)\b")),
    # research
    Rule("res.tool", "research", 0.85, tool=_rx(r"^(?:WebSearch|WebFetch|ctx_fetch_and_index)\Z", re.ASCII)),
    Rule("res.url", "research", 0.55, body=_rx(r"https?://\S+")),
    Rule("res.words", "research", 0.6,
         body=_rx(r"\b(?:research|investigat(?:e|ion)|compar(?:e|ison)|alternatives?|options|benchmarks?|docs? (?:say|says)|documentation|literature|survey|pros and cons|look(?:ing)? into|evaluate)\b")),
    # development
    Rule("dev.edit", "development", 0.85, kinds=("edit",)),
    Rule("dev.tool", "development", 0.85, tool=_rx(r"^(?:Edit|Write|MultiEdit|NotebookEdit)\Z", re.ASCII)),
    Rule("dev.path", "development", 0.55, kinds=("edit", "tool_call"),
         path=_rx(r"\.(?:ts|tsx|js|jsx|mjs|cjs|py|rs|go|java|cs|rb|sql|css|html|json)\Z")),
    Rule("dev.words", "development", 0.6,
         body=_rx(r"\b(?:implement(?:ed|ing|s)?|refactor(?:ed|ing)?|add(?:ed|ing)? (?:a |an |the )?(?:function|method|class|endpoint|module|feature|flag|option)|renam(?:e|ed|es)|function|npm (?:install|i)|build)\b")),
]


def _rec(rec: Any, name: str) -> Any:
    if isinstance(rec, dict):
        return rec.get(name)
    try:
        return getattr(rec, name)
    except AttributeError:
        return rec[name]


def _rule_fires(r: Rule, kind: str, role: str | None, tool: str | None, path: str | None, body: str) -> bool:
    if r.kinds is not None and kind not in r.kinds:
        return False
    if r.roles is not None and not (role and role in r.roles):
        return False
    if r.tool is not None and not (tool and r.tool.search(tool)):
        return False
    if r.path is not None and not (path and r.path.search(path)):
        return False
    if r.body is not None and not r.body.search(body):
        return False
    return True


def classify_record(rec: Any) -> list[Classification]:
    """Classify one record (object, dict or sqlite3.Row with kind/role/tool/path/body_redacted)."""
    kind, body_full = _rec(rec, "kind"), _rec(rec, "body_redacted")
    role, tool, path = _rec(rec, "role"), _rec(rec, "tool"), _rec(rec, "path")
    body = body_full[:BODY_SCAN_LIMIT] if len(body_full) > BODY_SCAN_LIMIT else body_full
    acc: dict[str, list[Any]] = {}  # category -> [miss, best_rule]
    for r in RULES:
        if not _rule_fires(r, kind, role, tool, path, body):
            continue
        cur = acc.get(r.category)
        if cur is None:
            acc[r.category] = [1 - r.weight, r]
        else:
            cur[0] *= 1 - r.weight
            if r.weight > cur[1].weight:
                cur[1] = r
    out: list[Classification] = []
    for category, (miss, best) in acc.items():
        confidence = math.floor(min(0.98, 1 - miss) * 1000 + 0.5) / 1000  # JS Math.round semantics
        if confidence >= MIN_CONFIDENCE:
            out.append(Classification(category, confidence, best.id))
    out.sort(key=lambda c: (-c.confidence, c.category))
    if not out:
        return [Classification("general", 0.3, "general.fallback")]
    return out[:MAX_LABELS]
