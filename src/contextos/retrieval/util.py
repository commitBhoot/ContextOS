"""Small pure helpers shared by the retrieval modules."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from .errors import ContextError

CATEGORIES = ["architecture", "development", "debugging", "research", "planning", "decisions", "testing", "general"]
TIERS = ["raw", "extracted", "generated"]


def jdumps(o: Any) -> str:
    """JSON.stringify equivalent: compact separators, no ASCII escaping."""
    return json.dumps(o, separators=(",", ":"), ensure_ascii=False)


def nbytes(s: str) -> int:
    return len(s.encode("utf-8", "surrogatepass"))


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()


def norm_text(s: str) -> str:
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def round2(n: float) -> int | float:
    r = math.floor(n * 100 + 0.5) / 100  # JS Math.round semantics (half up)
    return int(r) if r == int(r) else r


def clamp01(n: float) -> float:
    return 0 if n < 0 else 1 if n > 1 else n


def to_iso(ms: float) -> str:
    ms = int(ms)
    dt = datetime.fromtimestamp(ms // 1000, tz=timezone.utc)
    frac = ms % 1000
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + (f".{frac:03d}" if frac else "") + "Z"


def to_day(ms: float) -> str:
    return to_iso(ms)[:10]


def sess8(ext: str | None) -> str:
    return ext[:8] if ext else "-"


def shingles(norm: str) -> set[str]:
    """Char 5-gram shingles of normalised text (whole text when shorter than 5 chars)."""
    if len(norm) < 5:
        return {norm}
    return {norm[i:i + 5] for i in range(len(norm) - 4)}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def trunc_marker(s: str, mx: int) -> str:
    """Cut to <= mx chars total, ending with the marker `...[+N]` (N = chars removed)."""
    if len(s) <= mx:
        return s
    cut = max(0, mx - 10)
    while True:
        marker = f"…[+{len(s) - cut}]"
        if cut + len(marker) <= mx or cut == 0:
            return s[:cut] + marker
        cut -= 1


def sentence_truncate(s: str, max_chars: int) -> str:
    """Cut to a sentence (or word) boundary within max_chars; appends an ellipsis."""
    if len(s) <= max_chars:
        return s
    room = max(0, max_chars - 1)
    head = s[:room]
    m = max(head.rfind(". "), head.rfind("! "), head.rfind("? "), head.rfind("\n"))
    if m >= room * 0.5:
        return head[:m + 1].rstrip() + "…"
    sp = head.rfind(" ")
    return (head[:sp] if sp >= room * 0.5 else head).rstrip() + "…"


_UNITS = {"s": 1e3, "m": 6e4, "h": 36e5, "d": 864e5, "w": 6048e5}
_DUR = re.compile(r"^(\d+)\s*([smhdw])$")


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse_time(v: Any, now: float, field: str) -> float:
    """ISO-8601 string, epoch-ms number, or duration like 7d / 36h (relative to now)."""
    if _is_num(v):
        return v
    if isinstance(v, str):
        m = _DUR.match(v.strip())
        if m:
            return now - int(m.group(1)) * _UNITS[m.group(2)]
        try:
            dt = datetime.fromisoformat(v.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(round(dt.timestamp() * 1000))
        except ValueError:
            pass
    raise ContextError("INVALID_ARGUMENT", f"bad time value for {field}", field)


def encode_cursor(o: int, h: str) -> str:
    return base64.urlsafe_b64encode(jdumps({"o": o, "h": h}).encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(c: str | None, h: str) -> int:
    if not c:
        return 0
    try:
        x = json.loads(base64.urlsafe_b64decode(c + "=" * (-len(c) % 4)).decode("utf-8"))
        o = x["o"]
        if x["h"] == h and isinstance(o, int) and not isinstance(o, bool) and o >= 0:
            return o
    except Exception:  # noqa: BLE001 - any malformed cursor is CURSOR_EXPIRED
        pass
    raise ContextError("CURSOR_EXPIRED", "cursor invalid or query changed", "restart the query without cursor")


def adapter_code(adapter: str | None) -> str:
    return "cm" if adapter == "context-mode" else "cc" if adapter == "claude-transcript" else "x"


_SECRET_RES = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}", re.A),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}", re.A),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.A | re.I),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b", re.A),
]


def redact_args(args: Any) -> str:
    """Args for compile_log.request: strings capped and obvious secrets masked."""
    def walk(v: Any) -> Any:
        if isinstance(v, str):
            s = v
            for rx in _SECRET_RES:
                s = rx.sub("[REDACTED]", s)
            return s[:300] + "…" if len(s) > 300 else s
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v[:50]]
        if isinstance(v, dict):
            return {str(k): walk(x) for k, x in v.items()}
        return v
    return jdumps(walk({} if args is None else args))
