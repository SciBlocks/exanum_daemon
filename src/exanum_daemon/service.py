"""`exanum-daemon service install|uninstall`: the daemon as a systemd user service.

The daemon must outlive the terminal it was started from — a calculation, a
conversation, a terminal in the browser all go through it — so the installed
form is a user service: started at login, restarted when it fails, stopped
cleanly (SIGTERM runs the app's shutdown and stops docker-ctrl and the
gateway). A daemon REPLACED by another of the same user exits 0 and is
deliberately not restarted: the newer one is the one the user wants.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from collections.abc import Callable
from pathlib import Path

from . import layout

UNIT = "exanum-daemon.service"

Run = Callable[..., subprocess.CompletedProcess]


def unit_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "systemd" / "user" / UNIT


def unit_text(executable: Path, config: dict) -> str:
    server = config.get("server") or ""
    path = config.get("path") or os.environ.get("PATH", "")
    return textwrap.dedent(f"""\
        [Unit]
        Description=exanum daemon: your agents, packs and files{f', connected to {server}' if server else ''}
        Wants=network-online.target
        After=network-online.target

        [Service]
        Type=simple
        ExecStart={executable} run
        # systemd's own PATH finds neither a Node.js installed by nvm nor uv.
        Environment=PATH={path}
        # The model's key, written by the user (0600). Optional.
        EnvironmentFile=-{layout.env_file()}
        Restart=on-failure
        RestartSec=10
        TimeoutStopSec=40

        [Install]
        WantedBy=default.target
        """)


def install(*, start: bool, run: Run = subprocess.run) -> Path:
    config = layout.read_config()
    if not config.get("server"):
        raise SystemExit("no server configured: run `exanum-daemon setup --server <address>` "
                         "first, so the service knows where to connect")
    executable = layout.bin_link()
    if not executable.exists():
        raise SystemExit(f"{executable} is missing: run `exanum-daemon setup` first")
    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(executable, config), encoding="utf-8")
    print(f"written: {path}", flush=True)
    if start:
        if not shutil.which("systemctl"):
            raise SystemExit("systemctl not found: start the daemon with `exanum-daemon run`")
        run(["systemctl", "--user", "daemon-reload"], check=True)
        run(["systemctl", "--user", "enable", "--now", UNIT], check=True)
        print(textwrap.dedent(f"""\
            started. Follow it with:   journalctl --user -u {UNIT} -f
            To keep it running when you are logged out:   loginctl enable-linger $USER"""),
              flush=True)
    return path


def uninstall(*, run: Run = subprocess.run) -> bool:
    path = unit_path()
    if shutil.which("systemctl"):
        run(["systemctl", "--user", "disable", "--now", UNIT], check=False)
    if not path.exists():
        return False
    path.unlink()
    if shutil.which("systemctl"):
        run(["systemctl", "--user", "daemon-reload"], check=False)
    return True
