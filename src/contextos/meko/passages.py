"""Local passage index over the project's own code and design documents.

Documents (as returned by ``contextos.meko.docs.collect``) are split along their structure into
passages: Markdown sections by heading, Python modules by top-level definitions and class methods,
SQL scripts by statement. Passages are kept in memory and ranked with SQLite FTS5's BM25, with the
path and heading weighted above the body, identifiers split into their snake_case / camelCase parts,
and a small re-ranking step that rewards passages covering more of the distinct query terms.
"""
from __future__ import annotations

import ast
import math
import re
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterable

__all__ = ["Passage", "PassageIndex", "split_document", "terms"]

MAX_CHARS = 2400        # passages above this are cut into overlapping windows
WINDOW_OVERLAP = 300
CANDIDATES = 60         # FTS hits considered by the re-ranker
CACHE_SIZE = 256        # remembered queries

# BM25 column weights: path, heading, body.
WEIGHTS = (4.0, 6.0, 1.0)
COVER_BASE = 1.0        # re-rank: score * (COVER_BASE + idf-weighted term coverage)
HEAD_BOOST = 1.0        #          * (1 + HEAD_BOOST * idf-weighted file-name/heading coverage)

STOPWORDS = frozenset("""
a an and are as at be been but by can could did do does doing for from had has have how i if in into
is it its me my of on or our should so than that the their them then there these they this those to
up was we were what when where which while who whom why will with would you your about any all also
just only own same such too very s t not no nor out over under again further once here both each
few more most other some""".split())

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*|[0-9]+")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_WRAPPED = re.compile(r"\A# (?P<path>[^\n]+)\n\n```(?P<lang>\w*)\n(?P<body>.*)\n```\n?\Z", re.S)


@dataclass(frozen=True)
class Passage:
    path: str
    heading: str
    text: str


# ---------------------------------------------------------------------------------------------
# Tokenising
# ---------------------------------------------------------------------------------------------

def _parts(word: str) -> list[str]:
    """A word and, for compound identifiers, its pieces (lower case)."""
    pieces = [p.lower() for p in _CAMEL.findall(word)]
    whole = word.lower()
    return pieces if pieces == [whole] or not pieces else [whole, *pieces]


def terms(text: str, *, query: bool = False) -> list[str]:
    """Lower-case search terms: identifiers split on ``_`` and case changes, whole forms kept."""
    out: list[str] = []
    for raw in re.findall(r"[A-Za-z0-9_]+", text):
        chunks = [c for c in raw.split("_") if c]
        if len(chunks) > 1:
            out.append("".join(chunks).lower())      # snake_case joined, so 'item_id' ~ 'itemid'
        for chunk in chunks:
            for word in _WORD.findall(chunk):
                out.extend(_parts(word))
    if query:
        seen: dict[str, None] = {}
        for t in out:
            if t not in STOPWORDS and (len(t) > 1 or t.isdigit()):
                seen.setdefault(t, None)
        return list(seen)
    return out


def _file_stem(path: str) -> str:
    """The file name without folders or extension, e.g. 'redact' or '02-schema-notes'."""
    name = path.rsplit("/", 1)[-1]
    if name in ("__init__.py", "__main__.py"):
        name = path.rsplit("/", 2)[-2] if "/" in path else name
    return re.sub(r"\.(md|py|sql)$", "", name).replace("-", " ")


def _path_terms(path: str) -> str:
    stem = re.sub(r"\.(md|py|sql)$", "", path)
    return " ".join(terms(stem.replace("/", " ").replace("-", " ").replace(".", " ")))


# ---------------------------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------------------------

def _text(document) -> tuple[str, str]:
    content = document.content
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    path = str(document.path)
    match = _WRAPPED.match(content)
    if match and not path.endswith(".md"):
        content = match.group("body")
    return path, content


def _windows(text: str) -> list[str]:
    """Cut a long passage at line boundaries into overlapping windows."""
    if len(text) <= MAX_CHARS:
        return [text]
    lines = text.splitlines(keepends=True)
    out, current, size = [], [], 0
    for line in lines:
        if current and size + len(line) > MAX_CHARS:
            out.append("".join(current))
            keep, kept = [], 0
            for prev in reversed(current):
                if kept + len(prev) > WINDOW_OVERLAP:
                    break
                keep.insert(0, prev)
                kept += len(prev)
            current, size = keep, kept
        current.append(line)
        size += len(line)
    if current and "".join(current).strip():
        out.append("".join(current))
    return out


def _markdown(text: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, list[str]]] = []
    trail: list[tuple[int, str]] = []
    heading, body, fenced = "", [], False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        match = None if fenced else _HEADING.match(line)
        if match:
            sections.append((heading, body))
            level, title = len(match.group(1)), match.group(2).strip()
            trail = [(lv, t) for lv, t in trail if lv < level] + [(level, title)]
            heading, body = " > ".join(t for _, t in trail), [line]
        else:
            body.append(line)
    sections.append((heading, body))
    return [(h, "\n".join(b).strip()) for h, b in sections if "\n".join(b).strip()]


def _python(text: str) -> list[tuple[str, str]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _python_fallback(text)
    lines = text.splitlines()

    def span(node) -> tuple[int, int]:
        start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])]) - 1
        # Attach the comment block right above a definition.
        while start > 0 and lines[start - 1].lstrip().startswith("#"):
            start -= 1
        return start, node.end_lineno

    out: list[tuple[str, str]] = []
    module_lines: list[str] = []
    cursor = 0
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in tree.body:
        if not isinstance(node, defs):
            continue
        start, end = span(node)
        module_lines.extend(lines[cursor:start])
        cursor = end
        block = "\n".join(lines[start:end])
        if isinstance(node, ast.ClassDef):
            methods = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            if len(block) > MAX_CHARS and methods:
                head_end = span(methods[0])[0]
                rest = [n for n in node.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
                header = lines[start:head_end]
                for n in rest:  # class attributes after the first method
                    if n.lineno - 1 >= head_end:
                        header += lines[n.lineno - 1:n.end_lineno]
                out.append((f"class {node.name}", "\n".join(header)))
                for m in methods:
                    s, e = span(m)
                    out.append((f"{node.name}.{m.name}", "\n".join(lines[s:e])))
                continue
            out.append((f"class {node.name}", block))
        else:
            out.append((f"def {node.name}", block))
    module_lines.extend(lines[cursor:])
    module = "\n".join(module_lines).strip()
    if module:
        doc = ast.get_docstring(tree)
        out.insert(0, ("module" + (f": {doc.splitlines()[0]}" if doc else ""), module))
    return out


def _python_fallback(text: str) -> list[tuple[str, str]]:
    out, heading, body = [], "module", []
    for line in text.splitlines():
        match = re.match(r"(?:async\s+)?(def|class)\s+(\w+)", line)
        if match:
            out.append((heading, "\n".join(body)))
            heading, body = f"{match.group(1)} {match.group(2)}", []
        body.append(line)
    out.append((heading, "\n".join(body)))
    return [(h, b.strip()) for h, b in out if b.strip()]


_SQL_HEAD = re.compile(
    r"^\s*(CREATE\s+(?:UNIQUE\s+|VIRTUAL\s+|TEMP\s+)*(?:TABLE|INDEX|TRIGGER|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"[\w.\"]+|INSERT\s+INTO\s+[\w.\"]+|PRAGMA\s+\w+|ALTER\s+TABLE\s+\w+|DROP\s+\w+\s+[\w.]+|\w+)", re.I)
_SQL_BANNER = re.compile(r"^--\s*-{5,}")


def _sql(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    section = ""
    pending: list[str] = []      # comments waiting for their statement
    statement: list[str] = []
    in_trigger = False
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not statement:
            if _SQL_BANNER.match(stripped):
                # A banner: '-- ----', '-- title', '-- ----'. The title names the section.
                titles = []
                j = i + 1
                while j < len(lines) and lines[j].strip().startswith("--") and not _SQL_BANNER.match(lines[j].strip()):
                    titles.append(lines[j].strip().lstrip("-").strip())
                    j += 1
                if j < len(lines) and _SQL_BANNER.match(lines[j].strip()):
                    if pending:
                        out.append((section or "header", "\n".join(pending)))
                        pending = []
                    section = titles[0] if titles else section
                    pending = lines[i:j + 1]
                    i = j + 1
                    continue
            if not stripped or stripped.startswith("--"):
                pending.append(line)
                i += 1
                continue
        statement.append(line)
        if re.match(r"\s*CREATE\s+(TEMP\s+)?TRIGGER", line, re.I):
            in_trigger = True
        code = re.sub(r"--.*$", "", line).rstrip()
        ended = (re.search(r"\bEND\s*;$", code, re.I) is not None) if in_trigger else code.endswith(";")
        if ended:
            first = next(s for s in statement if s.strip())
            match = _SQL_HEAD.match(first)
            name = re.sub(r"\s+", " ", match.group(1)) if match else first.strip()[:60]
            heading = f"{section} > {name}" if section else name
            out.append((heading, "\n".join(pending + statement).strip()))
            pending, statement, in_trigger = [], [], False
        i += 1
    rest = "\n".join(pending + statement).strip()
    if rest:
        out.append((section or "trailer", rest))
    return out


def _carry_bare_headings(pieces: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Markdown sections holding only their heading line are folded into the next section."""
    out: list[tuple[str, str]] = []
    carry = ""
    for heading, text in pieces:
        if _HEADING.match(text) and "\n" not in text:
            carry += text + "\n"
            continue
        out.append((heading, carry + text))
        carry = ""
    if carry:
        out.append((pieces[-1][0], carry.strip()))
    return out


def split_document(document) -> list[Passage]:
    """Passages of one document, split along its structure."""
    path, text = _text(document)
    if path.endswith(".py"):
        pieces = _python(text)
    elif path.endswith(".sql"):
        pieces = _sql(text)
    else:
        pieces = _carry_bare_headings(_markdown(text))
    passages = []
    for heading, body in pieces:
        windows = _windows(body)
        for n, window in enumerate(windows):
            label = heading if len(windows) == 1 else f"{heading} ({n + 1}/{len(windows)})"
            passages.append(Passage(path, label, window.strip()))
    return passages


# ---------------------------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------------------------

class PassageIndex:
    """BM25 search over structure-aware passages, held in an in-memory SQLite FTS5 table."""

    def __init__(self, documents: Iterable, *, cache_size: int = CACHE_SIZE):
        self.passages: list[Passage] = [p for d in documents for p in split_document(d)]
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.execute("CREATE VIRTUAL TABLE passage USING fts5(path, heading, body, "
                         "tokenize = 'porter unicode61')")
        self._db.executemany(
            "INSERT INTO passage(rowid, path, heading, body) VALUES (?, ?, ?, ?)",
            ((i, _path_terms(p.path), " ".join(terms(p.heading)), " ".join(terms(p.text)))
             for i, p in enumerate(self.passages)))
        self._stems: dict[str, str] = {}
        # Per-passage stem sets for the re-ranker: all text, and the path + heading only.
        self._bag = [{self._stem(t) for t in terms(f"{p.path} {p.heading} {p.text}")} for p in self.passages]
        self._head = [{self._stem(t) for t in terms(f"{_file_stem(p.path)} {p.heading}")} for p in self.passages]
        df: dict[str, int] = {}
        for bag in self._bag:
            for s in bag:
                df[s] = df.get(s, 0) + 1
        n = max(len(self.passages), 1)
        self._idf = {s: math.log(1 + (n - c + 0.5) / (c + 0.5)) for s, c in df.items()}
        self._cache: OrderedDict[tuple[str, int], list[tuple[str, str, str, float]]] = OrderedDict()
        self._cache_size = cache_size

    def __len__(self) -> int:
        return len(self.passages)

    def _stem(self, term: str) -> str:
        """A light stem of a term (memoised), used only by the re-ranker's coverage counts."""
        if term not in self._stems:
            self._stems[term] = _porter(term)
        return self._stems[term]

    def search(self, query: str, limit: int = 5) -> list[tuple[str, str, str, float]]:
        """The best passages for a question as (path, heading, text, score), best first."""
        query_terms = terms(query, query=True)
        if not query_terms or limit <= 0:
            return []
        key = (" ".join(sorted(query_terms)), limit)
        if key in self._cache:
            self._cache.move_to_end(key)
            return list(self._cache[key])

        match = " OR ".join(f'"{t}"' for t in query_terms)
        rows = self._db.execute(
            "SELECT rowid, -bm25(passage, ?, ?, ?) FROM passage WHERE passage MATCH ? "
            "ORDER BY bm25(passage, ?, ?, ?) LIMIT ?",
            (*WEIGHTS, match, *WEIGHTS, CANDIDATES)).fetchall()

        stems = {self._stem(t) for t in query_terms}
        weight = {s: self._idf.get(s, 0.0) for s in stems}
        total = sum(weight.values()) or 1.0
        results = []
        for rowid, score in rows:
            p = self.passages[rowid]
            coverage = sum(weight[s] for s in stems & self._bag[rowid]) / total
            head_hits = sum(weight[s] for s in stems & self._head[rowid]) / total
            final = score * (COVER_BASE + coverage) * (1.0 + HEAD_BOOST * head_hits)
            results.append((p.path, p.heading, p.text, round(final, 4)))
        results.sort(key=lambda r: -r[3])
        results = results[:limit]

        self._cache[key] = results
        if len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return list(results)


def _porter(word: str) -> str:
    """A light suffix stripper, close enough to Porter for coverage counting."""
    for suffix, repl in (("ational", "ate"), ("ization", "ize"), ("ations", "ate"), ("ation", "ate"),
                         ("ies", "y"), ("ied", "y"), ("sses", "ss"), ("ness", ""), ("ments", "ment"),
                         ("ing", ""), ("ed", ""), ("es", ""), ("s", ""), ("ly", "")):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)] + repl
            break
    if word.endswith("e") and len(word) > 4:
        word = word[:-1]
    return word
