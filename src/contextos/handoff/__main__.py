"""``python -m contextos.handoff`` or ``python <path>/handoff/__main__.py`` (hook commands use the latter so they need
no PYTHONPATH and work from any directory)."""
from __future__ import annotations

import os
import sys

if not __package__:  # run as a file: drop handoff/ from sys.path, add src/
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != _here]
    sys.path.insert(0, os.path.dirname(os.path.dirname(_here)))

try:
    from contextos.handoff.cli import main
except BaseException as _e:  # noqa: BLE001 - a broken install must not break the session either
    if sys.argv[1:2] == ["hook"]:
        sys.stderr.write(f"contextos.handoff: import failed: {type(_e).__name__}: {_e}\n")
        sys.exit(0)
    raise

if __name__ == "__main__":
    sys.exit(main())
