"""The daemon's side of the relay: dial out, stay connected, answer.

The user's machine cannot be dialled into, so the daemon opens the connection
(`<server>/daemon/connect`) and keeps it, reconnecting with backoff when it
drops. It serves exactly one user — the one the server names in its `Hello` —
and refuses any request frame naming somebody else (thin-server.md §6). A
browser's WebSocket (a terminal, a JupyterLab kernel) comes as `ws-*` frames and
is served on the same app, under the same check.

One active daemon per user: when the server closes this connection because a
newer one replaced it, the daemon STOPS instead of reconnecting. Two daemons
that each reconnected on being replaced would take turns forever.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack

import httpx
import websockets
from exanum_relay import (Cancel, Error, Hello, Request, WsClose, WsData, WsOpen, decode,
                          encode)
from pydantic import ValidationError

from .bridge import lifespan, serve, serve_socket
from .signin import SignInRequired

log = logging.getLogger(__name__)

#: Close code the server sends to a daemon a newer connection replaced.
REPLACED = 4000

TokenSource = Callable[[], Awaitable[str]]
AppFactory = Callable[[str], object]


class Replaced(Exception):
    """Another daemon of the same user took over; this one must not come back."""


def ws_url(server: str) -> str:
    """`http(s)://host[:port][/prefix]` -> the daemon's WebSocket address."""
    base = server.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + "/daemon/connect"


class Daemon:
    def __init__(self, server: str, token: TokenSource, app_factory: AppFactory, *,
                 min_backoff: float = 1.0, max_backoff: float = 30.0) -> None:
        self.url = ws_url(server)
        self.token = token
        self.app_factory = app_factory
        self.min_backoff = min_backoff
        self.max_backoff = max_backoff
        self.owner: str | None = None
        #: The app, built once for the owner and kept across reconnections: a
        #: dropped socket must not restart the agents, the collector, the panels.
        self._app = None
        self._stack = AsyncExitStack()
        #: Set while a connection is up and greeted; for callers and tests.
        self.connected = asyncio.Event()

    async def run_forever(self) -> None:
        """Connect, serve, and reconnect after a drop — until replaced."""
        async with self._stack:                 # the app's lifespan ends with the daemon
            await self._loop()

    async def _app_for(self, owner: str):
        if self._app is None:
            served = self.app_factory(owner)
            asgi = getattr(served, "asgi", served)
            if getattr(served, "run_lifespan", False):
                await self._stack.enter_async_context(lifespan(asgi))
            self._app = asgi
        elif owner != self.owner:
            raise Replaced()                    # a daemon serves one user, for life
        return self._app

    async def _loop(self) -> None:
        delay = self.min_backoff
        while True:
            try:
                await self.run_once()
                delay = self.min_backoff         # a clean session resets the backoff
            except Replaced:
                log.warning("another daemon of %s connected to %s: this one stops",
                            self.owner, self.url)
                return
            except SignInRequired as exc:
                # Not a reason to stop: the user signs in from another terminal
                # (`exanum-daemon login`), and the next attempt finds it.
                log.warning("%s — retrying in %.0f s", exc, self.max_backoff)
                self.connected.clear()
                await asyncio.sleep(self.max_backoff)
                continue
            except (OSError, websockets.WebSocketException, httpx.HTTPError) as exc:
                # httpx: the token is fetched from the same server, so a server
                # that is down fails there first — measured, the daemon died on
                # it instead of waiting for the server to come back.
                log.warning("connection to %s failed: %s; retrying in %.0f s",
                            self.url, exc, delay)
            self.connected.clear()
            await asyncio.sleep(delay * (0.8 + 0.4 * random.random()))
            delay = min(delay * 2, self.max_backoff)

    async def run_once(self) -> None:
        """One connection, served until it closes."""
        token = await self.token()
        async with websockets.connect(
            self.url, additional_headers={"Authorization": f"Bearer {token}"},
            max_size=None,
        ) as ws:
            hello = decode(await ws.recv())
            if not isinstance(hello, Hello):
                raise websockets.InvalidMessage(f"expected hello, got {hello.type}")
            app = await self._app_for(hello.user)
            self.owner = hello.user
            log.info("connected to %s as %s", self.url, hello.user)
            self.connected.set()
            await self._serve(ws, app)

    async def _serve(self, ws, app) -> None:
        lock = asyncio.Lock()
        running: dict[str, asyncio.Task] = {}
        #: An open WebSocket's inbox: the server's WsData and WsClose for it.
        sockets: dict[str, asyncio.Queue] = {}

        async def send(frame) -> None:
            async with lock:
                await ws.send(encode(frame))

        async def handle(frame: Request) -> None:
            try:
                await serve(app, frame, send)
            except asyncio.CancelledError:
                pass
            except websockets.ConnectionClosed:
                pass
            finally:
                running.pop(frame.id, None)

        async def handle_socket(frame: WsOpen, inbox: asyncio.Queue) -> None:
            try:
                await serve_socket(app, frame, send, inbox)
            except asyncio.CancelledError:
                pass
            except websockets.ConnectionClosed:
                pass
            finally:
                running.pop(frame.id, None)
                sockets.pop(frame.id, None)

        try:
            async for text in ws:
                try:
                    frame = decode(text)
                except ValidationError as exc:
                    log.warning("malformed frame from the server: %s", exc)
                    continue
                if isinstance(frame, WsOpen):
                    if frame.user != self.owner:
                        log.error("refused a socket for %r: this daemon serves %r",
                                  frame.user, self.owner)
                        await send(WsClose(id=frame.id, code=1008,
                                           reason=f"this daemon serves {self.owner}"))
                        continue
                    inbox: asyncio.Queue = asyncio.Queue()
                    sockets[frame.id] = inbox
                    running[frame.id] = asyncio.create_task(handle_socket(frame, inbox))
                elif isinstance(frame, (WsData, WsClose)):
                    inbox = sockets.get(frame.id)
                    if inbox is not None:
                        inbox.put_nowait(frame)
                elif isinstance(frame, Request):
                    if frame.user != self.owner:
                        # A second check, not a second trust: the server routes,
                        # and a misrouted frame is a bug this daemon catches.
                        log.error("refused a request for %r: this daemon serves %r",
                                  frame.user, self.owner)
                        await send(Error(id=frame.id,
                                         reason=f"this daemon serves {self.owner}"))
                        continue
                    running[frame.id] = asyncio.create_task(handle(frame))
                elif isinstance(frame, Cancel):
                    task = running.pop(frame.id, None)
                    if task is not None:
                        task.cancel()
        except websockets.ConnectionClosed:
            pass
        finally:
            for task in list(running.values()):
                task.cancel()
        if ws.close_code == REPLACED:
            raise Replaced()
