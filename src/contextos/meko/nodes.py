"""A short-lived, in-memory copy of the datapack, split into topic nodes.

A question uses only the items that match it.
Matching is by shared words, which is cruder than Meko's search, so a weak match counts as a miss.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .blocks import topic_of

TTL_SECONDS = 300.0       # other agents may add memories, so the copy expires
MIN_MATCH = 0.5           # share of the question's words an item must contain
MIN_WORDS = 2             # one shared word is chance, so it counts as a miss

_STOP = frozenset("a about an and any are as at be by can did do does ever for from has have how in is it of on "
                  "or our the their them there this to use used was we what when where which who why with you".split())


def words(text: str) -> frozenset[str]:
    """Content words with common endings removed, so "changed" and "changes" match."""
    found = set()
    for word in re.findall(r"[a-z0-9]+", text.lower().replace("_", " ")):
        if word not in _STOP:
            found.add(_stem(word))
    return frozenset(found)


def _stem(word: str) -> str:
    """Enough to join plurals and verb forms: classes/class, policies/policy, logged/log, changes/changed."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    stem = word
    if word.endswith(("sses", "uses")):
        stem = word[:-2]
    elif word.endswith("ing") and len(word) > 5:
        stem = word[:-3]
    elif word.endswith("ed") and len(word) > 4:
        stem = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 3:
        stem = word[:-1]
    if stem != word and len(stem) > 3 and stem[-1] == stem[-2] and stem[-1] not in "lsz":
        stem = stem[:-1]                       # logg -> log, runn -> run
    return stem[:-1] if len(stem) > 3 and stem.endswith("e") else stem


@dataclass(frozen=True)
class Item:
    id: str | None
    text: str
    topic: str
    words: frozenset[str]


class NodeCache:
    def __init__(self, memories: list[tuple[str | None, str]], *, clock=time.monotonic) -> None:
        self._clock = clock
        self._loaded = clock()
        self.nodes: dict[str, list[Item]] = {}
        for memory_id, text in memories:
            topic = topic_of(text)
            self.nodes.setdefault(topic, []).append(Item(memory_id, text, topic, words(text)))

    def fresh(self) -> bool:
        return self._clock() - self._loaded < TTL_SECONDS

    def lookup(self, query: str, limit: int) -> tuple[str, list[tuple[Item, float]]] | None:
        """(where it came from, matches), or None on a miss."""
        asked = words(query)
        if not asked:
            return None
        wanted = topic_of(query)
        scored = []
        for topic, items in self.nodes.items():
            for item in items:
                shared = len(asked & item.words)
                overlap = shared / len(asked)
                if overlap >= MIN_MATCH and shared >= min(MIN_WORDS, len(asked)):
                    # The question's own topic breaks ties.
                    scored.append((item, overlap + (0.05 if topic == wanted != "general" else 0.0)))
        if not scored:
            return None
        scored.sort(key=lambda pair: -pair[1])
        best = scored[0][1]
        matches = [pair for pair in scored if pair[1] >= 0.6 * best][:limit]
        return "cache", matches
