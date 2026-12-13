"""What the daemon answers with, in step 1 of the migration: one route.

Step 2 replaces this with today's platform backend, run in single-user mode
(thin-server.md §10).
"""

from __future__ import annotations

from fastapi import FastAPI

from . import __version__


def build_app(owner: str) -> FastAPI:
    app = FastAPI(title="exanum-daemon")

    @app.get("/daemon/ping")
    async def ping() -> dict:
        return {"pong": True, "daemon": __version__, "user": owner}

    return app
