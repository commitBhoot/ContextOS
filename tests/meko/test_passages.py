from dataclasses import dataclass

from contextos.meko.docs import collect
from contextos.meko.passages import PassageIndex, split_document, terms


@dataclass(frozen=True)
class Doc:
    path: str
    content: bytes


def _wrapped(path: str, code: str) -> Doc:
    """The shape docs.collect gives code files."""
    return Doc(path, f"# {path}\n\n```{path.rsplit('.', 1)[1]}\n{code}\n```\n".encode())


MARKDOWN = Doc("docs/design/02-schema-notes.md", b"""# Schema notes

Intro text about the store.

## Retention

Raw records are kept for ninety days, then purged by the retention job.

```sh
# not a heading: inside a code fence
```

### Purge detection

Checkpoints carry an identity fingerprint so a purge upstream is noticed.

## Redaction

Secrets are replaced before anything is written.
""")

PYTHON = _wrapped("src/contextos/ingest/redact.py", '''"""Secret redaction at ingest."""
import re

PATTERN = re.compile("x")


# Replaces every match with a marker.
def redact_text(text: str) -> str:
    """Hide secrets."""
    return PATTERN.sub("[REDACTED]", text)


class RankingConfig:
    """Weights for ranking."""
    weight = 1

    def check_weights(self):
        return self.weight > 0
''')

SQL = _wrapped("src/contextos/core/schema.sql", """-- Store schema
PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------
-- project + access control
-- ---------------------------------------------------------------
CREATE TABLE project (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL  -- display name; ends here;
) STRICT;

-- who may read a project
CREATE TABLE project_acl (
  project_id INTEGER NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('owner','reader'))
) STRICT;

CREATE TRIGGER project_touch AFTER UPDATE ON project BEGIN
  UPDATE project SET name = new.name WHERE id = new.id;
END;
""")


def test_terms_split_identifiers_and_keep_whole_forms():
    assert terms("search_project_context") == ["searchprojectcontext", "search", "project", "context"]
    assert terms("RankingConfig") == ["rankingconfig", "ranking", "config"]
    assert terms("parseHTTPResponse") == ["parsehttpresponse", "parse", "http", "response"]
    assert terms("How does the router rank?", query=True) == ["router", "rank"]


def test_markdown_splits_on_headings_with_breadcrumbs_and_ignores_fences():
    passages = split_document(MARKDOWN)
    headings = [p.heading for p in passages]
    assert headings == ["Schema notes", "Schema notes > Retention", "Schema notes > Retention > Purge detection",
                        "Schema notes > Redaction"]
    assert "not a heading" in passages[1].text


def test_python_splits_on_definitions_and_unwraps_the_fence():
    passages = {p.heading: p for p in split_document(PYTHON)}
    assert set(passages) == {"module: Secret redaction at ingest.", "def redact_text", "class RankingConfig"}
    function = passages["def redact_text"].text
    assert function.startswith("# Replaces every match") and "```" not in function
    assert "PATTERN = re.compile" in passages["module: Secret redaction at ingest."].text


def test_large_classes_are_split_into_methods(monkeypatch):
    import contextos.meko.passages as module
    monkeypatch.setattr(module, "MAX_CHARS", 100)
    passages = {p.heading: p.text for p in split_document(PYTHON)}
    assert passages["RankingConfig.check_weights"].lstrip().startswith("def check_weights")
    assert "weight = 1" in passages["class RankingConfig"] and "def " not in passages["class RankingConfig"]


def test_sql_splits_per_statement_with_section_names():
    passages = split_document(SQL)
    headings = [p.heading for p in passages]
    assert "PRAGMA foreign_keys" in headings
    assert "project + access control > CREATE TABLE project" in headings
    acl = next(p for p in passages if p.heading.endswith("CREATE TABLE project_acl"))
    assert acl.text.startswith("-- who may read a project") and "STRICT" in acl.text
    trigger = next(p for p in passages if "TRIGGER" in p.heading)
    assert trigger.text.rstrip().endswith("END;") and "UPDATE project SET" in trigger.text


def test_long_passages_are_windowed_with_overlap(monkeypatch):
    import contextos.meko.passages as module
    monkeypatch.setattr(module, "MAX_CHARS", 200)
    monkeypatch.setattr(module, "WINDOW_OVERLAP", 50)
    body = "\n".join(f"line {i} about retention windows" for i in range(30))
    passages = split_document(Doc("notes.md", f"# Long\n{body}\n".encode()))
    assert len(passages) > 2 and all(len(p.text) <= 200 for p in passages)
    assert passages[0].heading == f"Long (1/{len(passages)})"
    assert passages[0].text.splitlines()[-1] == passages[1].text.splitlines()[0]


def test_search_ranks_the_right_passage_first():
    index = PassageIndex([MARKDOWN, PYTHON, SQL])
    path, heading, text, score = index.search("how long are raw records retained before purge?")[0]
    assert (path, heading) == ("docs/design/02-schema-notes.md", "Schema notes > Retention") and score > 0
    assert index.search("who can read a project, which roles")[0][1].endswith("CREATE TABLE project_acl")
    assert index.search("ranking config weights")[0][1] == "class RankingConfig"
    assert index.search("redact text")[0][0] == "src/contextos/ingest/redact.py"


def test_search_results_are_sorted_limited_and_cached():
    index = PassageIndex([MARKDOWN, PYTHON, SQL])
    results = index.search("project", limit=2)
    assert len(results) == 2 and results[0][3] >= results[1][3]
    assert index.search("the PROJECT?", limit=2) == results       # same terms -> cached answer
    results.clear()
    assert len(index.search("project", limit=2)) == 2              # callers cannot spoil the cache
    assert index.search("") == [] and index.search("the of and") == []
    assert index.search("zzzunknownword") == []
    assert index.search('"quoted" OR NEAR(x) -- AND *') is not None  # FTS syntax is neutralised


def test_indexes_the_real_project(tmp_path):
    (tmp_path / "src/contextos/core").mkdir(parents=True)
    (tmp_path / "src/contextos/core/tokens.py").write_text(
        "def count_tokens(text):\n    \"\"\"Estimate tokens as chars / 4.\"\"\"\n    return len(text) // 4\n")
    (tmp_path / "README.md").write_text("# Demo\n\n## Setup\n\nRun pip install.\n")
    index = PassageIndex(collect(tmp_path))
    assert index.search("how are tokens counted")[0][:2] == ("src/contextos/core/tokens.py", "def count_tokens")
    assert index.search("setup install")[0][:2] == ("README.md", "Demo > Setup")
