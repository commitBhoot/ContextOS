"""Group items by topic so one Meko memory holds related notes. Grouping is by keyword, not by a model."""
from __future__ import annotations

import hashlib
import re
from typing import Iterable

from .sink import Memory

# First match wins; anything else is "general".
_TOPICS = tuple((name, re.compile(pattern, re.I)) for name, pattern in (
    ("redaction and privacy", r"redact|secret|privacy|allow-?list|forbidden|unknown_project"),
    ("storage and raw records", r"raw record|source_record|hash|version \d|immutab|schema|database|trigger|sqlite"),
    ("search and ranking", r"search|rank|router|fts|retriev|tier"),
    ("context budget", r"token|budget|compile"),
    ("ingest and sources", r"ingest|context mode|transcript|adapter|events"),
    ("classification", r"classif|extract|rule|constraint|decision"),
))


def topic_of(text: str) -> str:
    return next((name for name, pattern in _TOPICS if pattern.search(text)), "general")


def make_blocks(memories: Iterable[Memory], *, max_items: int = 5, max_chars: int = 1500) -> list[Memory]:
    """Pack memories of one topic into blocks. The key depends on the members, so a changed block is new."""
    groups: dict[str, list[list[Memory]]] = {}
    for memory in memories:
        chunks = groups.setdefault(topic_of(memory.text), [[]])
        size = sum(len(m.text) for m in chunks[-1])
        if chunks[-1] and (len(chunks[-1]) >= max_items or size + len(memory.text) > max_chars):
            chunks.append([])
        chunks[-1].append(memory)

    blocks = []
    for topic, chunks in groups.items():
        for members in chunks:
            key = hashlib.sha256(("block" + "".join(sorted(m.key for m in members))).encode()).hexdigest()
            lines = [f"ContextOS notes on {topic}:"]
            lines += ["- " + " ".join(m.text.split()).lstrip("- ") for m in members]
            metadata = {"origin": "contextos", "item_key": key, "kind": "block", "topic": topic,
                        "items": ",".join(str(m.item_id) for m in members)}
            blocks.append(Memory(members[0].item_id, key, "block", "\n".join(lines), metadata))
    return blocks
