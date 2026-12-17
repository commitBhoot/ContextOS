"""Decision supersession / conflict detection by rule.

Writes derived relation rows (tier extracted, rule_id recorded). Raw is never touched; items are never
deleted; revert_relation() undoes a flag.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

SUPERSEDE_RULE = "supersede.same_subject"
CONFLICT_RULE = "conflict.same_subject"

_F = re.IGNORECASE | re.ASCII


@dataclass(frozen=True)
class Subject:
    name: str
    terms: tuple[str, ...]
    hint: re.Pattern[str] | None = None


def _h(p: str) -> re.Pattern[str]:
    return re.compile(p, _F)


SUBJECTS: list[Subject] = [
    Subject("storage", ("sqlite", "postgres", "postgresql", "mysql", "mongodb", "redis", "duckdb", "lmdb", "leveldb"),
            _h(r"\b(?:db|database|storage|persist\w*)\b")),
    Subject("language", ("typescript", "javascript", "python", "rust", "golang", "java", "kotlin"), _h(r"\blanguage\b")),
    Subject("test-framework", ("jest", "vitest", "mocha", "pytest", "node:test"), _h(r"\btest (?:framework|runner)\b")),
    Subject("bundler", ("webpack", "vite", "esbuild", "rollup", "tsup", "parcel"), _h(r"\bbundl\w+\b")),
    Subject("http-framework", ("express", "fastify", "koa", "hono", "nestjs"), _h(r"\b(?:http|web) (?:framework|server)\b")),
    Subject("auth", ("jwt", "oauth", "session cookies", "api keys"), _h(r"\bauth\w*\b")),
    Subject("package-manager", ("npm", "pnpm", "yarn", "bun"), _h(r"\bpackage manager\b")),
    Subject("orm", ("prisma", "drizzle", "typeorm", "sequelize", "knex"), _h(r"\borm\b")),
    Subject("search", ("fts5", "elasticsearch", "meilisearch", "lunr"), _h(r"\b(?:full-text|search engine)\b")),
]

_NEGATED_TAIL = re.compile(
    r"\b(?:instead of|rather than|replac(?:e|es|ing) (?:the )?|no longer (?:use|using) |over )\s*([^,.;]*)", _F)
_NEGATIVE = re.compile(r"\b(?:don'?t|do not|never|avoid|stop using|no longer (?:use|using)|drop|without)\b", _F)
SUPERSEDE_SIGNAL = re.compile(
    r"\b(?:instead|switch(?:ed|ing)? to|replac(?:e|es|ed|ing)|no longer|migrat(?:e|ed|ing) to|mov(?:e|ed|ing) to)\b", _F)
_QA_ANSWER = re.compile(r"->\s*A:\s*(.+)\Z", _F | re.DOTALL)
_ARROW = re.compile(r"->\s*(.+)\Z", _F | re.DOTALL)


def _term_re(t: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(t)}(?!\w)", _F)


_TERM_RES = {t: _term_re(t) for s in SUBJECTS for t in s.terms}


@dataclass(frozen=True)
class DecisionFacts:
    subject: str | None
    objects: list[str]
    negative: bool


def decision_facts(title: str, body: str) -> DecisionFacts:
    """Heuristic subject/objects/polarity of a decision. Objects = options chosen (tails like 'instead of X' excluded)."""
    text = body if body and len(body) > len(title) else title
    qa = _QA_ANSWER.search(text) or _ARROW.search(title)
    answer = qa.group(1) if qa else text
    stripped = _NEGATED_TAIL.sub(" ", answer)
    best: tuple[str, int] | None = None
    objects: list[str] = []
    for s in SUBJECTS:
        for t in s.terms:
            m = _TERM_RES[t].search(stripped)
            if not m:
                continue
            objects.append(f"{s.name}:{t}")
            if best is None or m.start() < best[1]:
                best = (s.name, m.start())
    subject = best[0] if best else None
    if not subject:
        for s in SUBJECTS:
            if s.hint and s.hint.search(text):
                subject = s.name
                break
    prefix = f"{subject}:"
    in_subject = sorted(o[len(prefix):] for o in objects if o.startswith(prefix))
    return DecisionFacts(subject, in_subject, _NEGATIVE.search(answer) is not None)


@dataclass
class SupersedeStats:
    supersedes: int = 0
    conflicts: int = 0


_ADD_REL = """INSERT OR IGNORE INTO relation(project_id,src_type,src_id,dst_type,dst_id,type,tier,confidence,rule_id,created_at)
     VALUES (?,'item',?,'item',?,?,'extracted',?,?,?)"""


def detect_supersession(db: sqlite3.Connection, project_id: int, now: int) -> SupersedeStats:
    rows = [dict(r) for r in db.execute(
        """SELECT i.id, i.project_id, i.title, i.body, i.status, i.first_seen_at, r.kind AS kind_rec, r.role AS role_rec
             FROM item i LEFT JOIN source_record r ON r.id = i.primary_record_id
            WHERE i.project_id=? AND i.kind='decision' ORDER BY i.first_seen_at, i.id""", (project_id,))]
    facts = {r["id"]: decision_facts(r["title"], r["body"]) for r in rows}
    stats = SupersedeStats()
    for j, b in enumerate(rows):
        fb = facts[b["id"]]
        if not fb.subject or not fb.objects or b["status"] == "superseded":
            continue
        for a in rows[:j]:
            fa = facts[a["id"]]
            if a["status"] != "open" or fa.subject != fb.subject or not fa.objects:
                continue
            same_objects = "|".join(fa.objects) == "|".join(fb.objects)
            if same_objects and fa.negative == fb.negative:
                continue  # restatement, not a change
            has_rel = db.execute(
                """SELECT 1 FROM relation WHERE src_type='item' AND dst_type='item' AND type IN ('supersedes','conflicts_with')
                     AND ((src_id=? AND dst_id=?) OR (src_id=? AND dst_id=?))""",
                (b["id"], a["id"], a["id"], b["id"])).fetchone()
            if has_rel:
                continue
            b_signal = SUPERSEDE_SIGNAL.search(b["title"] + " " + b["body"]) is not None
            b_user = b["kind_rec"] == "decision" or b["role_rec"] == "user"
            if b_signal or b_user:
                conf = 0.85 if b_signal and b_user else 0.75 if b_signal else 0.7
                res = db.execute(_ADD_REL, (project_id, b["id"], a["id"], "supersedes", conf, SUPERSEDE_RULE, now))
                if res.rowcount > 0:
                    stats.supersedes += 1
                db.execute("UPDATE item SET status='superseded', updated_at=? WHERE id=? AND status='open'",
                           (now, a["id"]))
                a["status"] = "superseded"
            else:
                res = db.execute(_ADD_REL, (project_id, b["id"], a["id"], "conflicts_with", 0.6, CONFLICT_RULE, now))
                if res.rowcount > 0:
                    stats.conflicts += 1
    return stats


def revert_relation(db: sqlite3.Connection, relation_id: int, now: int) -> bool:
    """Undo a derived supersedes/conflicts_with flag. Only touches those relation types."""
    rel = db.execute("SELECT id, type, dst_type, dst_id FROM relation WHERE id=?", (relation_id,)).fetchone()
    if rel is None or rel["type"] not in ("supersedes", "conflicts_with"):
        return False
    db.execute("DELETE FROM relation WHERE id=?", (rel["id"],))
    if rel["type"] == "supersedes" and rel["dst_type"] == "item":
        other = db.execute("SELECT 1 FROM relation WHERE type='supersedes' AND dst_type='item' AND dst_id=?",
                           (rel["dst_id"],)).fetchone()
        if other is None:
            db.execute("UPDATE item SET status='open', updated_at=? WHERE id=? AND status='superseded'",
                       (now, rel["dst_id"]))
    return True
