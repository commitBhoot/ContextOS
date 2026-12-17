"""Per-tool input schemas, hand-written validators and JSON Schema generation (stdlib only)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable

from .service_types import Json, ToolError

CATS = ("architecture", "development", "debugging", "research", "planning", "decisions", "testing", "general")
TIERS = ("raw", "extracted", "generated")
KINDS = ("decision", "issue", "implementation", "dependency", "constraint", "fact")


@dataclass(frozen=True)
class Str:
    min: int = 1
    max: int = 200

    def check(self, v: Any) -> str | None:
        if not isinstance(v, str):
            return "must be a string"
        if len(v) < self.min or len(v) > self.max:
            return f"length must be {self.min}..{self.max}"
        return None

    def schema(self) -> Json:
        return {"type": "string", "minLength": self.min, "maxLength": self.max}


@dataclass(frozen=True)
class Int:
    min: int
    max: int

    def check(self, v: Any) -> str | None:
        if isinstance(v, bool) or not isinstance(v, int):
            return "must be an integer"
        if v < self.min or v > self.max:
            return f"must be between {self.min} and {self.max}"
        return None

    def schema(self) -> Json:
        return {"type": "integer", "minimum": self.min, "maximum": self.max}


@dataclass(frozen=True)
class Num:
    min: float
    max: float

    def check(self, v: Any) -> str | None:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)):
            return "must be a number"
        if v < self.min or v > self.max:
            return f"must be between {self.min:g} and {self.max:g}"
        return None

    def schema(self) -> Json:
        return {"type": "number", "minimum": self.min, "maximum": self.max}


@dataclass(frozen=True)
class Bool:
    def check(self, v: Any) -> str | None:
        return None if isinstance(v, bool) else "must be a boolean"

    def schema(self) -> Json:
        return {"type": "boolean"}


@dataclass(frozen=True)
class Enum:
    values: tuple[str, ...]

    def check(self, v: Any) -> str | None:
        if not isinstance(v, str) or v not in self.values:
            return "must be one of: " + ", ".join(self.values)
        return None

    def schema(self) -> Json:
        return {"type": "string", "enum": list(self.values)}


@dataclass(frozen=True)
class Arr:
    item: Enum

    def check(self, v: Any) -> str | None:
        if not isinstance(v, list):
            return "must be an array"
        for i, x in enumerate(v):
            err = self.item.check(x)
            if err:
                return f"item {i} {err}"
        return None

    def schema(self) -> Json:
        return {"type": "array", "items": self.item.schema()}


Spec = Str | Int | Num | Bool | Enum | Arr

_project = Str(1, 200)
_budget = Int(100, 8000)
_limit = Int(1, 50)
_cursor = Str(1, 500)
_ts = Str(1, 64)  # ISO-8601 or duration (7d, 36h)
_cats = Arr(Enum(CATS))


@dataclass(frozen=True)
class ToolSchema:
    description: str
    fields: dict[str, Spec]
    required: tuple[str, ...] = ()
    # Cross-field rule: returns (field, message) on violation.
    rule: Callable[[Json], tuple[str, str] | None] | None = None

    def validate(self, args: Any) -> Json:
        """Return a cleaned copy of args or raise ToolError(INVALID_ARGUMENT, msg, hint=field)."""
        if not isinstance(args, dict):
            raise ToolError("INVALID_ARGUMENT", "arguments must be an object", "(root)")
        unknown = [k for k in args if k != "contract" and k not in self.fields]
        if unknown:
            raise ToolError("INVALID_ARGUMENT", "unrecognized argument(s)", ",".join(map(str, unknown)))
        if "contract" in args and not isinstance(args["contract"], str):
            raise ToolError("INVALID_ARGUMENT", "contract must be a string", "contract")
        for f in self.required:
            if f not in args:
                raise ToolError("INVALID_ARGUMENT", f"{f} is required", f)
        for f, spec in self.fields.items():
            if f in args:
                err = spec.check(args[f])
                if err:
                    raise ToolError("INVALID_ARGUMENT", f"{f} {err}", f)
        if self.rule:
            bad = self.rule(args)
            if bad:
                raise ToolError("INVALID_ARGUMENT", bad[1], bad[0])
        return dict(args)

    def json_schema(self) -> Json:
        props: Json = {"contract": {"type": "string", "description": 'Contract version; only "1" is supported'}}
        props.update({k: v.schema() for k, v in self.fields.items()})
        out: Json = {"type": "object", "properties": props, "additionalProperties": False}
        if self.required:
            out["required"] = list(self.required)
        return out


def _need_path_or_topic(a: Json) -> tuple[str, str] | None:
    if "path" not in a and "topic" not in a:
        return ("path", "at least one of path or topic is required")
    return None


def _one_of_session_query(a: Json) -> tuple[str, str] | None:
    if ("session_id" in a) == ("query" in a):
        return ("session_id", "exactly one of session_id or query is required")
    return None


SCHEMAS: dict[str, ToolSchema] = {
    "search_project_context": ToolSchema(
        "Contract v1. Ranked lexical (FTS5) search across the project index for a free-text question.",
        {"project": _project, "query": Str(1, 500), "categories": _cats, "tiers": Arr(Enum(TIERS)),
         "since": _ts, "until": _ts, "min_score": Num(0, 1), "facets": Bool(), "limit": _limit,
         "cursor": _cursor, "token_budget": _budget},
        required=("query",)),
    "retrieve_session": ToolSchema(
        "Contract v1. Fetch one session by id: generated summary, extracted items, or raw records (drill-down from any ref).",
        {"project": _project, "session_id": Str(1, 200), "view": Enum(("summary", "items", "raw")),
         "categories": _cats, "around_ref": Str(1, 300), "limit": _limit, "cursor": _cursor,
         "token_budget": _budget},
        required=("session_id",)),
    "get_project_summary": ToolSchema(
        "Contract v1. Compact project orientation: overview, stack, open issues, constraints, status.",
        {"project": _project,
         "sections": Arr(Enum(("overview", "stack", "open_issues", "constraints", "status"))),
         "token_budget": _budget}),
    "get_architecture_decisions": ToolSchema(
        "Contract v1. List decision items with status so settled choices are not re-opened.",
        {"project": _project, "status": Arr(Enum(("open", "resolved", "superseded"))),
         "topic": Str(1, 500), "since": _ts, "limit": _limit, "cursor": _cursor, "token_budget": _budget}),
    "get_implementation_history": ToolSchema(
        "Contract v1. How a file, module or feature evolved (requires path or topic).",
        {"project": _project, "path": Str(1, 1000), "topic": Str(1, 500),
         "kinds": Arr(Enum(("implementation", "issue", "dependency"))), "since": _ts, "until": _ts,
         "order": Enum(("asc", "desc")), "limit": _limit, "cursor": _cursor, "token_budget": _budget},
        rule=_need_path_or_topic),
    "get_related_sessions": ToolSchema(
        "Contract v1. Find sessions similar to a session id or a query (exactly one).",
        {"project": _project, "session_id": Str(1, 200), "query": Str(1, 500), "since": _ts,
         "limit": Int(1, 20), "token_budget": _budget},
        rule=_one_of_session_query),
    "get_recent_changes": ToolSchema(
        "Contract v1. What changed in the project since a point in time.",
        {"project": _project, "since": Str(1, 64), "kinds": Arr(Enum(KINDS)), "categories": _cats,
         "group_by": Enum(("none", "session", "kind")), "limit": _limit, "cursor": _cursor,
         "token_budget": _budget},
        required=("since",)),
    "compile_agent_context": ToolSchema(
        "Contract v1. Compile one token-budgeted, source-referenced context package for a task.",
        {"project": _project, "task": Str(1, 1000), "token_budget": Int(500, 8000), "categories": _cats,
         "since": _ts, "include": Arr(Enum(("summary", "decisions", "history", "changes", "sessions"))),
         "format": Enum(("structured", "markdown")), "min_tier": Enum(("extracted", "generated"))},
        required=("task",)),
}

TOOL_NAMES: tuple[str, ...] = tuple(SCHEMAS)
