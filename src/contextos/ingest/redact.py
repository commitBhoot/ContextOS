"""Deterministic secret redaction applied at ingest, before anything is persisted.

Output never contains the secret, nor a hash of it. Offsets refer to the REDACTED body
(Python string indices, i.e. code points) and cover the placeholder text.

The rules are written as their JavaScript (TS reference implementation) sources so that
RULESET_ID is identical across implementations; ``_to_python`` translates each source into an
equivalent Python pattern (JS ``\\s`` set, end-of-input ``$``, ASCII ``\\b``/``\\d``).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

__all__ = ["Redaction", "RedactResult", "DeepRedactResult", "RULESET_ID", "redact", "redact_deep"]

# ECMAScript WhiteSpace + LineTerminator (what JS \s matches), as a character-class body.
_JS_WS = r"\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def _to_python(src: str) -> str:
    r"""Translate the subset of JS regex syntax used here into Python ``re`` syntax."""
    out: list[str] = []
    i, in_class, n = 0, False, len(src)
    while i < n:
        c = src[i]
        if c == "\\" and i + 1 < n:
            nxt = src[i + 1]
            if in_class and src.startswith(r"\s\S]", i) and out and out[-1] == "[":
                out.append(r"\s\S")          # [\s\S] = any char in both dialects
                i += 4
                continue
            if nxt == "s":
                out.append(_JS_WS if in_class else f"[{_JS_WS}]")
            elif nxt == "S" and not in_class:
                out.append(f"[^{_JS_WS}]")
            else:
                out.append(src[i:i + 2])
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
        elif c == "[":
            in_class = True
            out.append(c)
            if i + 1 < n and src[i + 1] == "^":
                out.append("^")
                i += 1
            i += 1
            continue
        elif c == "$":
            out.append(r"\Z")                # JS '$' without the m flag = end of input only
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class _Rule:
    id: str
    kind: str
    js_source: str
    js_flags: str            # as RegExp.prototype.flags reports them ('g' / 'gi')
    group: int | None = None  # capture group holding the secret; whole match when None
    re: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        flags = re.ASCII | (re.IGNORECASE if "i" in self.js_flags else 0)
        object.__setattr__(self, "re", re.compile(_to_python(self.js_source), flags))


_PLACEHOLDER_JS = r"""^(?:\$\{?[A-Za-z_]|process\.env|os\.environ|env\(|<[^>]*>$|\*+$|\[REDACTED|x{3,}$|\.\.\.$|""$|''$)"""
_PLACEHOLDER_VALUE = re.compile(_to_python(_PLACEHOLDER_JS), re.ASCII | re.IGNORECASE)

# Ordered by priority: on overlapping matches, earlier start wins, then longer, then rule order.
_RULES: list[_Rule] = [
    _Rule("private_key_block", "private_key",
          r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|$)", "g"),
    _Rule("aws_access_key_id", "aws_key", r"\b(?:AKIA|ASIA|ABIA|ACCA|AGPA|AIDA|AROA|ANPA)[0-9A-Z]{16}\b", "g"),
    _Rule("aws_secret_access_key", "aws_key",
          r"""\baws_?secret_?(?:access_?)?key(?:_id)?["']?\s*[:=]\s*["']?([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])""", "gi", 1),
    _Rule("anthropic_api_key", "api_key", r"\bsk-ant-[A-Za-z0-9_-]{20,}", "g"),
    _Rule("openai_api_key", "api_key", r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}", "g"),
    _Rule("github_token", "token", r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})", "g"),
    _Rule("gitlab_token", "token", r"\bglpat-[A-Za-z0-9_-]{20,}", "g"),
    _Rule("slack_token", "token", r"\bxox[abposr]-[A-Za-z0-9-]{10,}", "g"),
    _Rule("google_api_key", "api_key", r"\bAIza[0-9A-Za-z_-]{35}", "g"),
    _Rule("stripe_key", "api_key", r"\b(?:sk|rk|pk)_(?:live|test)_[0-9A-Za-z]{16,}", "g"),
    _Rule("npm_token", "token", r"\bnpm_[A-Za-z0-9]{36}\b", "g"),
    _Rule("meko_token", "token", r"\bmko_tkn_[A-Za-z0-9_-]{16,}", "g"),
    _Rule("jwt", "token", r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", "g"),
    _Rule("bearer_token", "token",
          r"""\b(?:Bearer\s+|Authorization["']?\s*:\s*["']?(?:Token|Basic)\s+)([A-Za-z0-9._~+/-]{16,}=*)""", "g", 1),
    _Rule("url_credentials", "password", r"\b[a-z][a-z0-9+.-]*:\/\/[^\s:@/]+:([^\s@/]+)@", "gi", 1),
    _Rule("secret_assignment", "password",
          r"""\b[A-Za-z0-9_.-]*(?:password|passwd|pwd|passphrase|secret|api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|private[_-]?key|client[_-]?secret|credentials?)[A-Za-z0-9_.-]*["']?\s*(?::=|=|:)\s*("[^"\n]+"|'[^'\n]+'|[^\s,;'"`)\]}]+)""",
          "gi", 1),
]

RULESET_ID: str = "redact-v1-" + hashlib.sha256(
    "\n".join(f"{r.id}|{r.kind}|{r.js_source}|{r.js_flags}|{r.group or 0}" for r in _RULES).encode("utf-8")
).hexdigest()[:12]


@dataclass(frozen=True)
class Redaction:
    rule_id: str
    start: int
    end: int
    kind: str

    def to_dict(self) -> dict[str, Any]:
        return {"rule_id": self.rule_id, "start": self.start, "end": self.end, "kind": self.kind}


@dataclass(frozen=True)
class RedactResult:
    body: str
    redactions: list[Redaction]
    count: int
    ruleset: str


@dataclass(frozen=True)
class DeepRedactResult:
    value: Any
    count: int


@dataclass
class _Span:
    start: int
    end: int
    rule: _Rule
    order: int


def _group_span(m: re.Match[str], group: int) -> tuple[int, int] | None:
    g = m.group(group)
    if not g:
        return None
    # Locate the group within the match deterministically (last occurrence: value follows the key).
    rel = m.group(0).rfind(g)
    if rel < 0:
        return None
    return m.start() + rel, m.start() + rel + len(g)


def redact(text: str) -> RedactResult:
    """Redact secrets. Pure and deterministic for a given input and RULESET_ID."""
    spans: list[_Span] = []
    for order, rule in enumerate(_RULES):
        for m in rule.re.finditer(text):
            if m.end() == m.start():
                continue
            start, end = m.start(), m.end()
            if rule.group is not None:
                gs = _group_span(m, rule.group)
                if gs is None:
                    continue
                start, end = gs
                value = text[start:end]
                # Keep quotes around quoted values; redact only the content.
                if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                    start, end, value = start + 1, end - 1, value[1:-1]
                if not value or _PLACEHOLDER_VALUE.search(value):
                    continue
            spans.append(_Span(start, end, rule, order))
    spans.sort(key=lambda s: (s.start, -(s.end - s.start), s.order))
    chosen: list[_Span] = []
    last_end = -1
    for s in spans:
        if s.start < last_end:
            # Overlap: extend the previous span so no fragment of either secret survives.
            prev = chosen[-1]
            if s.end > prev.end:
                prev.end = s.end
            last_end = prev.end
            continue
        chosen.append(_Span(s.start, s.end, s.rule, s.order))
        last_end = s.end
    parts: list[str] = []
    out_len = 0
    cursor = 0
    redactions: list[Redaction] = []
    for s in chosen:
        chunk = text[cursor:s.start]
        parts.append(chunk)
        out_len += len(chunk)
        ph = f"[REDACTED:{s.rule.kind}]"
        redactions.append(Redaction(s.rule.id, out_len, out_len + len(ph), s.rule.kind))
        parts.append(ph)
        out_len += len(ph)
        cursor = s.end
    parts.append(text[cursor:])
    return RedactResult("".join(parts), redactions, len(redactions), RULESET_ID)


def redact_deep(value: Any) -> DeepRedactResult:
    """Redact every string inside a JSON-compatible value (used for upstream_meta)."""
    count = 0

    def walk(v: Any) -> Any:
        nonlocal count
        if isinstance(v, str):
            r = redact(v)
            count += r.count
            return r.body
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v

    return DeepRedactResult(walk(value), count)
