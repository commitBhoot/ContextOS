"""Source adapter #2: Claude Code transcripts (~/.claude/projects/<encoded-cwd>/<sessionId>.jsonl).

One stream per jsonl file (stream_key = path relative to the project dir, '/' separated).
Cursor = byte offset of the end of the last fully consumed line; source_epoch = file identity.
"""
from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from typing import Any

from contextos.core import Cursor, RawRecord

from ._jsutil import date_parse_ms, js_string, json_parse, json_stringify
from .contracts import AdapterAnomaly, StreamCheck, StreamPullResult
from .origin import apply_origin

__all__ = ["TRANSCRIPT_ADAPTER_VERSION", "map_transcript_line", "TranscriptFileAdapter", "TranscriptAdapter"]

TRANSCRIPT_ADAPTER_VERSION = "claude-transcript-adapter/2"
_CHUNK = 1 << 20
_JSONL_SUFFIX = re.compile(r"\.jsonl$")


def _list_jsonl(root: str) -> list[str]:
    out: list[str] = []

    def walk(d: str) -> None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                walk(e.path)
            elif e.is_file(follow_symlinks=False) and e.name.endswith(".jsonl"):
                out.append(e.path)

    walk(root)
    return sorted(out)


def _tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for c in content:
            if isinstance(c, dict):
                t = c.get("type")
                if t == "text" and isinstance(c.get("text"), str):
                    parts.append(c["text"])
                elif t == "image":
                    parts.append("[image]")
                else:
                    parts.append(f"[{js_string(t) if t is not None else 'unknown'}]")
            elif isinstance(c, list):
                parts.append("[unknown]")  # JS arrays are objects without .type
            else:
                parts.append(js_string(c))
        return "\n".join(parts)
    return "" if content is None else json_stringify(content)


def map_transcript_line(obj: dict[str, Any], rel: str, offset: int) -> list[RawRecord]:
    """Map one parsed transcript line to zero or more raw records. Unknown line/block types yield []."""
    line_type = obj.get("type")
    if line_type not in ("user", "assistant"):
        return []
    uuid = obj.get("uuid") if isinstance(obj.get("uuid"), str) else None
    msg = obj.get("message")
    if not uuid or msg is None or msg is False or msg == "" or msg == 0:
        return []
    if not isinstance(msg, dict):
        return []  # a primitive message has no content blocks
    ts = date_parse_ms(obj["timestamp"]) if isinstance(obj.get("timestamp"), str) else None
    session_key = obj["sessionId"] if isinstance(obj.get("sessionId"), str) else _JSONL_SUFFIX.sub("", rel, count=1)
    parent_ref = f"{rel}#{obj['parentUuid']}" if isinstance(obj.get("parentUuid"), str) else None
    base_meta: dict[str, Any] = {"uuid": uuid, "line_type": line_type}
    for k in ("cwd", "gitBranch", "isSidechain", "version", "requestId", "promptId"):
        if obj.get(k) is not None:
            base_meta[k] = obj[k]
    if isinstance(msg.get("model"), str):
        base_meta["model"] = msg["model"]
    occurred_at = ts if ts is not None else 0
    project_hint = obj["cwd"] if isinstance(obj.get("cwd"), str) else None
    content = msg.get("content")
    blocks: list[Any] = ([{"type": "text", "text": content}] if isinstance(content, str)
                         else content if isinstance(content, list) else [])

    def rec(ref: str, kind: str, role: str, tool: str | None, path: str | None, body: str,
            meta: dict[str, Any]) -> RawRecord:
        return RawRecord(source_ref=ref, stream_key=rel, source_seq=offset, kind=kind,  # type: ignore[arg-type]
                         role=role, tool=tool, path=path, turn=None, parent_ref=parent_ref,  # type: ignore[arg-type]
                         occurred_at=occurred_at, session_key=session_key, project_hint=project_hint,
                         body=body, meta=meta)

    out: list[RawRecord] = []
    for i, blk in enumerate(blocks):
        if not isinstance(blk, dict):
            continue
        ref = f"{rel}#{uuid}" if i == 0 else f"{rel}#{uuid}:{i}"
        meta = {**base_meta, "block": i, "block_type": blk.get("type")}
        btype = blk.get("type")
        if btype == "text" and isinstance(blk.get("text"), str) and len(blk["text"]) > 0:
            kind, role = ("prompt", "user") if line_type == "user" else ("assistant", "assistant")
            if line_type == "user":
                kind, role, meta = apply_origin(blk["text"], kind, role, meta,
                                                sidechain=obj.get("isSidechain") is True)
            out.append(rec(ref, kind, role, None, None, blk["text"], meta))
        elif btype == "tool_use" and line_type == "assistant":
            raw_input = blk.get("input")
            inp = raw_input if isinstance(raw_input, dict) else {}
            p = next((inp[k] for k in ("file_path", "notebook_path", "path") if isinstance(inp.get(k), str)), None)
            m = dict(meta)
            if "id" in blk:
                m["tool_use_id"] = blk["id"]
            out.append(rec(ref, "tool_call", "assistant", blk["name"] if isinstance(blk.get("name"), str) else None,
                           p, json_stringify(raw_input if raw_input is not None else {}), m))
        elif btype == "tool_result":
            m = dict(meta)
            if "tool_use_id" in blk:
                m["tool_use_id"] = blk["tool_use_id"]
            m["is_error"] = blk.get("is_error") is True
            out.append(rec(ref, "tool_result", "tool", None, None, _tool_result_text(blk.get("content")), m))
        # thinking / redacted_thinking / image / unknown blocks: skipped
    return out


def _first_line_hash(path: str) -> str:
    with open(path, "rb") as f:
        buf = f.read(65536)
    nl = buf.find(b"\n")
    if nl < 0:
        return "none"
    return hashlib.sha256(buf[:nl]).hexdigest()[:16]


class TranscriptFileAdapter:
    cursor_kind = "byte_offset"

    def __init__(self, path: str, stream_key: str) -> None:
        self.path = path
        self.stream_key = stream_key

    def info(self) -> dict[str, Any]:
        return {"name": "Claude Code transcript", "kind": "claude-transcript"}

    def probe(self) -> dict[str, Any]:
        return {"ok": True} if os.path.exists(self.path) else {"ok": False, "reason": "NOT_FOUND"}

    def check(self) -> StreamCheck:
        if not os.path.exists(self.path):
            return StreamCheck(epoch="", high_water=0, exists=False, mtime_ms=None)
        st = os.stat(self.path)
        return StreamCheck(epoch=f"ino:{st.st_ino}:first:{_first_line_hash(self.path)}", high_water=st.st_size,
                           exists=True, mtime_ms=st.st_mtime_ns // 1_000_000)

    def changed(self, since: Cursor | None) -> bool:
        if since is None:
            return True
        c = self.check()
        return not c.exists or c.epoch != since.source_epoch or c.high_water != int(since.value)

    def count_through(self, cursor: Cursor) -> None:
        return None

    def _scan(self, start: int, cb: Callable[[bytes, int, int], bool]) -> int:
        """Iterate complete lines from a byte offset. cb returns False to stop (after that line).

        Returns the offset just past the last consumed line; an incomplete trailing line is not consumed.
        """
        pos = start
        with open(self.path, "rb") as f:
            f.seek(start)
            carry = b""
            carry_start = start
            while True:
                chunk = f.read(_CHUNK)
                if not chunk:
                    break
                data = carry + chunk if carry else chunk
                line_start = 0
                while (nl := data.find(b"\n", line_start)) >= 0:
                    abs_start = carry_start + line_start
                    pos = carry_start + nl + 1
                    cont = cb(data[line_start:nl], abs_start, pos)
                    line_start = nl + 1
                    if not cont:
                        return pos
                carry = data[line_start:]
                carry_start += line_start
        return pos

    def missing_refs(self, refs: list[str]) -> list[str]:
        if not os.path.exists(self.path):
            return list(refs)
        present: set[str] = set()

        def cb(line: bytes, start: int, _end: int) -> bool:
            try:
                o = json_parse(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                return True
            if isinstance(o, dict):
                present.update(r.source_ref for r in map_transcript_line(o, self.stream_key, start))
            return True

        self._scan(0, cb)
        return [r for r in refs if r not in present]

    def pull(self, since: Cursor | None, limit: int) -> StreamPullResult:
        start = int(since.value) if since is not None else 0
        records: list[RawRecord] = []
        anomalies: list[AdapterAnomaly] = []
        stopped_early = False

        def cb(line: bytes, line_start: int, _end: int) -> bool:
            nonlocal stopped_early
            text = line.decode("utf-8", errors="replace")
            if text.endswith("\r"):
                text = text[:-1]
            if text.strip():
                obj: Any = None
                try:
                    obj = json_parse(text)
                except (ValueError, RecursionError) as e:
                    anomalies.append(AdapterAnomaly("parse_error", {
                        "stream": self.stream_key, "offset": line_start, "error": str(e)[:200]}))
                if isinstance(obj, dict):
                    records.extend(map_transcript_line(obj, self.stream_key, line_start))
            if len(records) >= limit:
                stopped_early = True
                return False
            return True

        nxt = self._scan(start, cb)
        epoch = self.check().epoch
        return StreamPullResult(records=records, next=Cursor(value=str(nxt), source_epoch=epoch),
                                exhausted=not stopped_early, anomalies=anomalies)


class TranscriptAdapter:
    adapter = "claude-transcript"
    adapter_version = TRANSCRIPT_ADAPTER_VERSION

    def __init__(self, project_dir: str | os.PathLike[str]) -> None:
        self.locator = os.fspath(project_dir)

    def info(self) -> dict[str, Any]:
        return {"name": "Claude Code transcripts", "kind": "claude-transcript"}

    def probe(self) -> dict[str, Any]:
        try:
            if not os.path.isdir(self.locator):
                return {"ok": False, "reason": "NOT_FOUND"}
            return {"ok": True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": f"PROBE_ERROR: {e}"}

    def streams(self) -> list[TranscriptFileAdapter]:
        return [TranscriptFileAdapter(p, os.path.relpath(p, self.locator).replace(os.sep, "/"))
                for p in _list_jsonl(self.locator)]

    def close(self) -> None:
        pass  # stateless
