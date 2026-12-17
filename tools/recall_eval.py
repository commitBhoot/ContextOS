"""Freeze a transcript and build its handoff history and note, for repeatable recall tests.

    python tools/recall_eval.py snapshot <transcript.jsonl> [--out data/private/eval]

The copy is kept, so ``rebuild`` makes a new note from exactly the same input after the code changes.
Everything lands under data/private (gitignored): it holds real conversation text.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("snapshot", "rebuild"))
    parser.add_argument("transcript", nargs="?")
    parser.add_argument("--out", default=os.path.join(ROOT, "data", "private", "eval"))
    args = parser.parse_args()
    frozen = os.path.join(args.out, "transcript.jsonl")
    if args.command == "snapshot":
        if not args.transcript:
            parser.error("snapshot needs a transcript path")
        os.makedirs(args.out, exist_ok=True)
        shutil.copyfile(args.transcript, frozen)

    store_dir = os.path.join(args.out, "store")
    shutil.rmtree(store_dir, ignore_errors=True)  # no carried-over items between runs
    os.environ["CONTEXTOS_HANDOFF_DIR"] = store_dir
    from contextos.handoff.store import save

    history, note = save(frozen, ROOT, "eval", "evaluation")
    for label, path in (("history", history), ("note", note)):
        shutil.copyfile(path, os.path.join(args.out, f"{label}.md"))
        print(f"{label}: {os.path.getsize(path)} bytes -> {os.path.join(args.out, label + '.md')}")


if __name__ == "__main__":
    main()
