"""Hand-labelled mini fixture (labels written from the intended meaning of each record)."""
from helpers import Fx


def _f(kind, body, labels, tool=None, path=None, role=None):
    return Fx(kind=kind, body=body, labels=tuple(labels), tool=tool, path=path, role=role)



LABELLED: list[Fx] = [
    _f("toolerr", 'TypeError: Cannot read properties of undefined (reading "id") at db.ts:42', ["debugging"], tool="Bash"),
    _f("prompt", "The ingest worker crashes with ENOENT when the checkpoint file is missing, can you look at it?", ["debugging"]),
    _f("assistant", "Root cause found: the cursor is read before the directory exists. Reproduce by deleting the folder.", ["debugging"]),
    _f("cmd", "node --test packages/core/test/*.test.ts", ["testing"], tool="Bash"),
    _f("edit", "add case for stale schema version", ["testing", "development"], tool="Edit", path="packages/core/test/db.test.ts"),
    _f("prompt", "Please add unit tests with fixtures for the redaction module and check the coverage.", ["testing"]),
    _f("edit", "export function openDb(path) { /* ... */ }", ["development"], tool="Edit", path="packages/core/src/db.ts"),
    _f("assistant", "I will refactor the helper function and rename the class so the module reads better.", ["development"]),
    _f("edit", "new file contents", ["development"], tool="Write", path="packages/ingest/src/adapter.ts"),
    _f("assistant", "The architecture has three layers: adapters, the store, and the compiler. Module boundaries are strict.", ["architecture"]),
    _f("tool_call", "read file", ["architecture"], tool="Read", path="docs/design/01-architecture.md"),
    _f("prompt", "What is the data model for sessions and how do the trade-offs look for a single database?", ["architecture"]),
    _f("decision", "Q: Which database? -> A: SQLite", ["decisions"]),
    _f("decision", "Q: Package manager? -> A: npm", ["decisions"]),
    _f("prompt", "Let's go with polling instead of file watchers for change detection.", ["decisions"]),
    _f("assistant", "We decided to keep the classifier rule-based for the MVP.", ["decisions"]),
    _f("prompt", "Make a plan for the next steps and prioritize the backlog for the sprint.", ["planning"]),
    _f("tool_call", "todos: ingest, classify, retrieval", ["planning"], tool="TodoWrite"),
    _f("assistant", "Roadmap: phase 1 ingest, phase 2 classify, milestone review after phase 3.", ["planning"]),
    _f("tool_call", "sqlite fts5 bm25 ranking", ["research"], tool="WebSearch"),
    _f("assistant", "I will investigate the alternatives and compare the options before touching code.", ["research"]),
    _f("tool_result", "See https://sqlite.org/fts5.html for tokenizer docs", ["research"], tool="WebFetch"),
    _f("prompt", "Thanks, sounds good.", ["general"]),
    _f("prompt", "ok", ["general"]),
    _f("assistant", "Done. Anything else you want me to look at?", ["general"]),
    _f("system", "session resumed", ["general"], role="system"),
    _f("cost", "tokens used: 1520", ["general"]),
    _f("toolerr", "npm ERR! test failed with exit code 1: 3 failing tests", ["debugging", "testing"], tool="Bash"),
    _f("assistant", "Fixed the failing test by mocking the clock; the test suite now passes.", ["debugging", "testing"]),
    _f("prompt", "We should switch to Postgres instead of SQLite, what are the trade-offs of the schema change?", ["decisions", "architecture"]),
    _f("assistant", "Plan: implement the adapter first, then add tests for the cursor module.", ["planning", "development", "testing"]),
    _f("edit", "clarify summary versioning", ["architecture", "development"], tool="Edit", path="docs/design/02-schema-notes.md"),
    _f("prompt", "Investigate why the build is broken and compare the failing commits.", ["debugging", "research", "development"]),
    _f("cmd", "ls -la", ["general"], tool="Bash"),
    _f("tool_result", "total 12\ndrwxr-xr-x 2 user user 4096 .", ["general"], tool="Bash"),
    _f("prompt", "Do you remember what we did yesterday?", ["general"]),
    _f("decision", "Q: Test runner? -> A: node:test", ["decisions", "testing"]),
]
