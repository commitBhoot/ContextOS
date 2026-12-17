"""Synthetic Claude Code transcript lines for handoff tests (no real data)."""
from __future__ import annotations

import itertools
import json
from typing import Any

_ids = itertools.count(1)
SECRET = "sk-ant-" + "Q" * 30


def _base(kind: str, **extra: Any) -> dict[str, Any]:
    n = next(_ids)
    return {"type": kind, "uuid": f"u{n}", "sessionId": "sess-1", "cwd": "/work/proj",
            "timestamp": f"2026-12-16T10:{n // 60 % 60:02d}:{n % 60:02d}.000Z", **extra}


def human(text: str, **extra: Any) -> dict[str, Any]:
    return _base("user", message={"role": "user", "content": text}, **extra)


def assistant(text: str) -> dict[str, Any]:
    return _base("assistant", message={"role": "assistant", "content": [{"type": "text", "text": text}]})


def call(tool: str, tid: str, **inp: Any) -> dict[str, Any]:
    return _base("assistant", message={"role": "assistant",
                                       "content": [{"type": "tool_use", "id": tid, "name": tool, "input": inp}]})


def result(tid: str, text: str, error: bool = False) -> dict[str, Any]:
    blk = {"type": "tool_result", "tool_use_id": tid, "content": text}
    if error:
        blk["is_error"] = True
    return _base("user", message={"role": "user", "content": [blk]})


def write_jsonl(path: Any, lines: list[dict[str, Any]], tail: str = "") -> str:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for o in lines:
            f.write(json.dumps(o) + "\n")
        f.write(tail)
    return str(path)


def sample() -> list[dict[str, Any]]:
    return [
        human("Please fix the parser bug in src/app/parse.py and run the tests"),
        human("<system-reminder>harness reminder text that is long enough</system-reminder>"),
        human("<task-notification>agent finished</task-notification>"),
        human("Caveat: local command output follows"),
        human("meta injected text that should not count", isMeta=True),
        assistant("Looking at the parser."),
        call("Edit", "t1", file_path="/work/proj/src/app/parse.py", old_string="a", new_string="b"),
        result("t1", "edited"),
        call("Write", "t2", file_path="/work/proj/src/app/broken.py", content="x"),
        result("t2", "permission denied", error=True),
        call("Bash", "t3", command="pytest -q tests/test_parse.py"),
        result("t3", "Exit code 1\nFAILED test_parse.py::test_a", error=True),
        call("Bash", "t4", command="pytest  -q tests/test_parse.py"),
        result("t4", "1 passed"),
        call("Bash", "t5", command="npm run lint"),
        result("t5", "Exit code 2\nlint error: unused var", error=True),
        human(f"Also my key is {SECRET} keep it out of logs"),
        call("Bash", "t6", command=f"curl -H 'Authorization: Bearer {'Z' * 24}' http://x"),
        result("t6", f"token={SECRET}", error=True),
        human("subagent instruction", isSidechain=True),
        assistant("Done: parser fixed, tests pass; lint still fails."),
    ]
