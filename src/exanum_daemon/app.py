"""What the daemon answers with: the platform's app, for its one user.

With `platform_backend` installed beside it (exanum_core, branch thin-server),
the daemon runs that whole app in role `daemon`: the head agent, the packs, the
workspace, the HAPS jobs — everything the thin server no longer holds
(thin-server.md §3). Its settings come from the environment, as they always
did (PLATFORM_WORKSPACE_ROOT, PLATFORM_PACKS_ROOT…); the role and the owner are
set here, from the server's Hello.

Without it — or with EXANUM_DAEMON_APP=ping — a one-route app answers
`/daemon/ping`, which is what step 1 of the migration verified.
"""

from __future__ import annotations

import importlib.util
import os
from dataclasses import dataclass

from fastapi import FastAPI

from . import __version__, state

APP_ENV = "EXANUM_DAEMON_APP"


@dataclass
class Served:
    """The ASGI app requests go to, and whether its lifespan must be run."""

    asgi: object
    run_lifespan: bool = False


def ping_app(owner: str) -> FastAPI:
    app = FastAPI(title="exanum-daemon")

    @app.get("/daemon/ping")
    async def ping() -> dict:
        return {"pong": True, "daemon": __version__, "user": owner}

    return app


def platform_available() -> bool:
    return importlib.util.find_spec("platform_backend") is not None


def platform_app(owner: str) -> Served:
    """The platform's app in role daemon, serving *owner* and nobody else.

    One owner per process: the app reads its role and owner from the
    environment when `platform_backend.main` is imported, which happens once.
    """
    current = os.environ.get("PLATFORM_DAEMON_USER")
    if current and current != owner:
        raise RuntimeError(f"this daemon already serves {current!r}, not {owner!r}: "
                           "one daemon process serves one user")
    os.environ["PLATFORM_ROLE"] = "daemon"
    os.environ["PLATFORM_DAEMON_USER"] = owner
    from platform_backend import main
    from platform_backend.core.config import get_settings

    settings = get_settings()
    # For `exanum-daemon key set`, typed later in some other shell (state.py).
    state.write({"owner": owner,
                 "secrets_root": str(settings.secrets_root),
                 "execution_root": str(settings.execution_root)})
    return Served(asgi=main.app, run_lifespan=True)


def build_app(owner: str) -> Served:
    choice = os.environ.get(APP_ENV, "").strip().lower()
    if choice == "ping" or (choice != "platform" and not platform_available()):
        return Served(asgi=ping_app(owner))
    return platform_app(owner)
