"""The daemon's side of the relay: dial out, stay connected, answer.

The user's machine cannot be dialled into, so the daemon opens the connection
(`<server>/daemon/connect`) and keeps it, reconnecting with backoff when it
drops. It serves exactly one user — the one the server names in its `Hello` —
and refuses any request frame naming somebody else (thin-server.md §6). The
`ws-*` frames (a browser's WebSocket) are still served on the same app, under
the same check; the server stopped opening any with the terminals.

One active daemon per user: when the server closes this connection because a
newer one replaced it, the daemon STOPS instead of reconnecting. Two daemons
that each reconnected on being replaced would take turns forever.

What the server checks before letting this daemon hold the link (exanum_core,
documentation/security/architecture.md, R11): a token issued to the daemon's
client; a fresh one before the current one expires (`Renew`, sent at three
quarters of its life); and, if another installation of the same user holds the
link, the user's consent — until then the server answers `Waiting` and this
daemon waits, saying so in its log. It tells the server which installation it is
(`x-exanum-daemon-id`, signin.installation_id) and on which host.
"""

from __future__ import annotations

import asyncio
import logging
import random
import socket as _socket
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack

import httpx
import websockets
from exanum_relay import (Cancel, Error, Hello, Renew, Renewed, Request, Waiting, WsClose,
                          WsData, WsOpen, decode, encode)
from pydantic import ValidationError

from .bridge import lifespan, serve, serve_socket
from .signin import SignInRequired, installation_id

log = logging.getLogger(__name__)

#: Close code the server sends to a daemon a newer connection replaced.
REPLACED = 4000
#: Its token expired before a fresh one reached the server: reconnect.
EXPIRED = 4001
#: The user refused this daemon from the page: stop, as when replaced.
REFUSED = 4003
#: Its token's life it renews at, as a fraction: early enough for a slow
#: Keycloak, late enough not to ask for a token every minute.
RENEW_AT = 0.75

TokenSource = Callable[[], Awaitable[str]]
AppFactory = Callable[[str], object]


class Replaced(Exception):
    """Another daemon of the same user took over; this one must not come back."""


class Refused(Exception):
    """The user refused this daemon from the page; it must not come back by itself."""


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
                 min_backoff: float = 1.0, max_backoff: float = 30.0,
                 installation: str | None = None, host: str | None = None) -> None:
        self.url = ws_url(server)
        #: Read when connecting, so that building a Daemon writes nothing.
        self.installation = installation
        self.host = host or _socket.gethostname()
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
            except Refused:
                log.error("refused from the page by the user of %s: this daemon stops. "
                          "If it was you, accept it next time; if it was not, someone "
                          "else holds this account's daemon sign-in", self.url)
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
        if self.installation is None:
            self.installation = installation_id()
        async with websockets.connect(
            self.url, additional_headers={"Authorization": f"Bearer {token}",
                                          "X-Exanum-Daemon-Id": self.installation,
                                          "X-Exanum-Daemon-Host": self.host},
            max_size=None,
        ) as ws:
            hello = await self._admitted(ws)
            app = await self._app_for(hello.user)
            self.owner = hello.user
            log.info("connected to %s as %s", self.url, hello.user)
            self.connected.set()
            await self._serve(ws, app, hello.expires_in)

    async def _admitted(self, ws) -> Hello:
        """The server's `Hello` — after a `Waiting`, as long as the user takes."""
        while True:
            try:
                frame = decode(await ws.recv())
            except websockets.ConnectionClosed:
                if ws.close_code == REFUSED:
                    raise Refused() from None
                raise
            if isinstance(frame, Hello):
                return frame
            if isinstance(frame, Waiting):
                log.warning("connected to %s but not admitted: %s (connected now: %s). "
                            "Accept this daemon in the page, or stop the other one.",
                            self.url, frame.reason, frame.holder or "unknown")
                continue
            raise websockets.InvalidMessage(f"expected hello, got {frame.type}")

    async def _serve(self, ws, app, expires_in: int | None = None) -> None:
        lock = asyncio.Lock()
        running: dict[str, asyncio.Task] = {}
        lease = {"expires_in": expires_in}
        renewed = asyncio.Event()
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

        async def renew() -> None:
            """Hand the server a fresh token before the current one expires."""
            while lease["expires_in"]:
                await asyncio.sleep(max(1.0, lease["expires_in"] * RENEW_AT))
                try:
                    token = await self.token()
                except Exception as exc:        # Keycloak down, sign-in revoked…
                    log.warning("no fresh token (%s): the server will close this link "
                                "when the current one expires, and the daemon reconnect",
                                exc)
                    return
                renewed.clear()
                await send(Renew(token=token))
                try:
                    await asyncio.wait_for(renewed.wait(), 30)
                except asyncio.TimeoutError:
                    log.warning("the server did not confirm the fresh token")
                    return

        renewing = asyncio.create_task(renew())
        try:
            async for text in ws:
                try:
                    frame = decode(text)
                except ValidationError as exc:
                    log.warning("malformed frame from the server: %s", exc)
                    continue
                if isinstance(frame, Renewed):
                    lease["expires_in"] = frame.expires_in
                    renewed.set()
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
            renewing.cancel()
            for task in list(running.values()):
                task.cancel()
        if ws.close_code == REPLACED:
            raise Replaced()
        if ws.close_code == REFUSED:
            raise Refused()
        if ws.close_code == EXPIRED:
            log.info("the server closed the link at the end of its token: reconnecting")
