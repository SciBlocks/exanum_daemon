"""Where a running daemon tells its own command line what it serves.

`exanum-daemon key set` runs in another process, typed by the user in any
shell, while the daemon runs wherever it was started — with its own
environment, its own working directory, its own idea of where the stores are.
Rather than ask the user to repeat all of that, the daemon writes it here when
it builds the platform's app: the owner, and the stores' absolute paths.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

STATE_ENV = "EXANUM_DAEMON_STATE"


def path() -> Path:
    explicit = os.environ.get(STATE_ENV)
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "exanum-daemon" / "daemon.json"


def write(data: dict) -> Path:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def read() -> dict:
    p = path()
    if not p.is_file():
        raise SystemExit(
            f"no daemon state at {p}: start the daemon once (exanum-daemon connect "
            f"<server>) so it records who it serves and where its stores are")
    return json.loads(p.read_text(encoding="utf-8"))
