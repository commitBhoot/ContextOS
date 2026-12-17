"""Small helpers that reproduce the JavaScript semantics the TS reference implementation relies on."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any

_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def well_formed(s: str) -> str:
    """Replace lone surrogates with U+FFFD (what JS does when encoding a string as UTF-8)."""
    return _LONE_SURROGATE.sub("\ufffd", s)


def utf8(s: str) -> bytes:
    return well_formed(s).encode("utf-8")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"Unexpected token {name} in JSON")


def json_parse(text: str) -> Any:
    """JSON.parse: like json.loads but NaN / Infinity are not JSON."""
    return json.loads(text, parse_constant=_reject_constant)


def json_stringify(v: Any) -> str:
    """JSON.stringify: compact, non-ASCII kept, lone surrogates escaped as \\uXXXX."""
    s = json.dumps(v, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return _LONE_SURROGATE.sub(lambda m: "\\u%04x" % ord(m.group(0)), s)


def js_string(v: Any) -> str:
    """String(v) for JSON-compatible values."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        if math.isfinite(v) and v == int(v):
            return str(int(v))
        return repr(v)
    if isinstance(v, (list, tuple)):
        return ",".join("" if x is None else js_string(x) for x in v)
    if isinstance(v, dict):
        return "[object Object]"
    return str(v)


_DATE_ONLY = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")


def date_parse_ms(s: str) -> int | None:
    """Date.parse for ISO-8601 strings; None when unparseable (JS NaN).

    Date-only forms are UTC, date-time forms without an offset are local time (as in JS).
    """
    try:
        if _DATE_ONLY.match(s):
            parts = [int(p) for p in s.split("-")] + [1, 1]
            dt = datetime(parts[0], parts[1], parts[2], tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.astimezone()
    except (ValueError, OverflowError):
        return None
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = dt - epoch
    return (delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000)


def to_number(v: Any) -> Any:
    """Number(v) for SQLite values: ints stay ints, integral floats become ints."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if math.isfinite(v) and v == int(v) else v
    if isinstance(v, (bytes, str)):
        try:
            f = float(v.strip() or 0)
        except ValueError:
            return math.nan
        return to_number(f)
    return math.nan
