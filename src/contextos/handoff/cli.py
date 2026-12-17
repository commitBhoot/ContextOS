"""CLI: ``hook`` (dispatch on hook_event_name), ``settings`` (print hook config), ``install`` (merge it),
``share``/``pull`` (the note through Meko; see share.py)."""
from __future__ import annotations

import json
import os
import sys
from typing import Any

__all__ = ["main", "run_hook", "settings_dict", "hook_command", "merge_settings", "install"]

TIMEOUTS = {"PreCompact": 60, "Stop": 30, "SessionEnd": 30, "SessionStart": 15}


def _err(msg: str) -> None:
    try:
        sys.stderr.write("contextos.handoff: " + " ".join(str(msg).split())[:300] + "\n")
    except Exception:  # noqa: BLE001
        pass


def run_hook(payload: dict[str, Any]) -> str | None:
    """Handle one hook event. Returns text to print on stdout, if any."""
    from .store import latest_note, save

    event = payload.get("hook_event_name")
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    session_id = str(payload.get("session_id") or "unknown")
    tpath = payload.get("transcript_path")
    if event in ("PreCompact", "Stop", "SessionEnd"):
        if not isinstance(tpath, str) or not os.path.isfile(tpath):
            raise FileNotFoundError(f"transcript not found: {tpath!r}")
        label = {"PreCompact": f"compaction ({payload.get('trigger') or 'unknown'})", "Stop": "the last reply",
                 "SessionEnd": f"session end ({payload.get('reason') or 'unknown'})"}[event]
        save(tpath, cwd, session_id, label)
        from .share import after_save

        after_save(cwd, event)  # does nothing unless the user ran ``auto on``
        return None
    if event == "SessionStart" and payload.get("source") in ("startup", "clear", "compact"):
        note = None
        if payload.get("source") != "compact":  # after compaction our own note is the newest
            from .share import shared_note

            note = shared_note(cwd)
        note = note or latest_note(cwd)
        if not note:
            return None
        return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": note}},
                          ensure_ascii=True)
    return None


def hook_command(python: str | None = None) -> str:
    """Absolute interpreter + absolute script path; needs no PYTHONPATH or cwd. Forward slashes, double quotes:
    valid in cmd.exe, PowerShell and sh."""
    py = os.path.abspath(python or sys.executable).replace("\\", "/")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "__main__.py").replace("\\", "/")
    return f'"{py}" "{script}" hook'


def settings_dict(python: str | None = None) -> dict[str, Any]:
    cmd = hook_command(python)

    def group(event: str, matcher: str | None) -> dict[str, Any]:
        g: dict[str, Any] = {"hooks": [{"type": "command", "command": cmd, "timeout": TIMEOUTS[event]}]}
        if matcher is not None:
            g = {"matcher": matcher, **g}
        return g

    return {"hooks": {"PreCompact": [group("PreCompact", None)],
                      "Stop": [group("Stop", None)],
                      "SessionEnd": [group("SessionEnd", None)],
                      "SessionStart": [group("SessionStart", "startup|clear|compact")]}}


def merge_settings(existing: dict[str, Any], ours: dict[str, Any]) -> dict[str, Any]:
    """Add our hook groups, replacing any older copy of ours; keep everything else. Idempotent."""
    out = dict(existing)
    hooks = dict(out.get("hooks") or {})
    for event, groups in ours["hooks"].items():
        mine = {h["command"] for g in groups for h in g["hooks"]}
        cur = []
        for g in hooks.get(event) or []:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                others = [h for h in g["hooks"] if not (isinstance(h, dict) and h.get("command") in mine)]
                if not others and g["hooks"]:
                    continue
                g = {**g, "hooks": others}
            cur.append(g)
        hooks[event] = cur + groups
    out["hooks"] = hooks
    return out


def install(cwd: str, python: str | None = None) -> str:
    from .store import _atomic_write

    path = os.path.join(cwd, ".claude", "settings.local.json")
    existing: dict[str, Any] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if text.strip():
            existing = json.loads(text)  # invalid JSON raises: never overwrite a file we cannot parse
            if not isinstance(existing, dict):
                raise ValueError(f"{path} is not a JSON object")
    merged = merge_settings(existing, settings_dict(python))
    _atomic_write(path, json.dumps(merged, indent=2) + "\n")
    return path


def _hook_main() -> int:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("hook input is not a JSON object")
        out = run_hook(payload)
        if out:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
    except BaseException as e:  # noqa: BLE001 - a hook must never break the session
        _err(f"{type(e).__name__}: {e}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else ""
    if cmd == "hook":
        return _hook_main()
    if cmd == "settings":
        sys.stdout.write(json.dumps(settings_dict(), indent=2) + "\n")
        return 0
    if cmd == "install":
        path = install(os.getcwd())
        sys.stdout.write(f"merged handoff hooks into {path}\n")
        return 0
    if cmd == "search":
        from .search import main as search_main

        return search_main(args[1:])
    if cmd in ("share", "pull", "auto"):
        from .share import main as share_main  # imported here so hooks never load the network code

        return share_main(args)
    sys.stderr.write("usage: python -m contextos.handoff {hook|settings|install|share|pull|auto|search}\n")
    return 2
