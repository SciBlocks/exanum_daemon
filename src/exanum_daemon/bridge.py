"""One relayed request, served by an ASGI app, answered as frames.

The daemon runs the app IN PROCESS: a `Request` frame becomes an ASGI call, and
what the app sends becomes `Response`, `Chunk`s and `End`. No TCP port is opened
on the user's machine, and a streamed answer (the chat's SSE) is relayed as it
is produced — each `http.response.body` message is one `Chunk`.

A WebSocket is served the same way (`serve_socket`): `WsOpen` becomes an ASGI
`websocket` call, the app's accept, messages and close become `WsAccept`,
`WsData` and `WsClose`, and the server's `WsData`/`WsClose` reach the app as
`websocket.receive`/`websocket.disconnect`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from exanum_relay import (Body, Chunk, End, Error, Request, Response, WsAccept, WsClose,
                          WsData, WsOpen)

log = logging.getLogger(__name__)

Send = Callable[[object], Awaitable[None]]


async def serve(app, frame: Request, send: Send) -> None:
    """Run *frame* through *app*; every frame of the answer goes to *send*.

    Cancelling the task running this is how a `Cancel` frame stops a request:
    the app then sees `http.disconnect`, as it would from a browser leaving.
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": frame.method,
        "scheme": "http",
        "path": frame.path,
        "raw_path": frame.path.encode(),
        "query_string": frame.query.encode(),
        "root_path": "",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1"))
                    for k, v in frame.headers],
        "client": ("relay", 0),
        "server": ("exanum-daemon", 0),
    }
    pending_body = [frame.body.raw()]
    gone = asyncio.Event()

    async def receive() -> dict:
        if pending_body:
            return {"type": "http.request", "body": pending_body.pop(), "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def asgi_send(message: dict) -> None:
        if message["type"] == "http.response.start":
            await send(Response(
                id=frame.id, status=message["status"],
                headers=[(k.decode("latin-1"), v.decode("latin-1"))
                         for k, v in message.get("headers", [])],
            ))
        elif message["type"] == "http.response.body":
            data = message.get("body", b"")
            if data:
                await send(Chunk(id=frame.id, body=Body.of(data)))

    try:
        await app(scope, receive, asgi_send)
    except asyncio.CancelledError:
        gone.set()
        raise
    except Exception as exc:  # the server turns it into a 502, with this reason
        await send(Error(id=frame.id, reason=f"{type(exc).__name__}: {exc}"))
        return
    await send(End(id=frame.id))


async def serve_socket(app, frame: WsOpen, send: Send, inbox: asyncio.Queue) -> None:
    """Run the WebSocket *frame* opens through *app*.

    *inbox* receives the server's `WsData` and `WsClose` for this socket. Every
    socket ends with exactly one `WsClose` sent, unless the server closed it
    first: before an accept it is the refusal, after it the app's close.
    """
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": frame.path,
        "raw_path": frame.path.encode(),
        "query_string": frame.query.encode(),
        "root_path": "",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1"))
                    for k, v in frame.headers],
        "client": ("relay", 0),
        "server": ("exanum-daemon", 0),
        "subprotocols": list(frame.subprotocols),
    }
    connected = False
    closed = False                              # a WsClose went either way

    async def receive() -> dict:
        nonlocal connected, closed
        if not connected:
            connected = True
            return {"type": "websocket.connect"}
        if closed:
            return {"type": "websocket.disconnect", "code": 1000}
        message = await inbox.get()
        if isinstance(message, WsData):
            if message.text is not None:
                return {"type": "websocket.receive", "text": message.text}
            return {"type": "websocket.receive",
                    "bytes": message.data.raw() if message.data else b""}
        closed = True                           # WsClose, or the link dropped
        return {"type": "websocket.disconnect", "code": getattr(message, "code", 1001)}

    async def asgi_send(message: dict) -> None:
        nonlocal closed
        kind = message["type"]
        if closed:
            return
        if kind == "websocket.accept":
            await send(WsAccept(id=frame.id, subprotocol=message.get("subprotocol")))
        elif kind == "websocket.send":
            if message.get("text") is not None:
                await send(WsData(id=frame.id, text=message["text"]))
            else:
                await send(WsData(id=frame.id, data=Body.of(message.get("bytes") or b"")))
        elif kind == "websocket.close":
            closed = True
            await send(WsClose(id=frame.id, code=message.get("code", 1000),
                               reason=message.get("reason") or ""))
        elif kind == "websocket.http.response.start":
            closed = True                       # a refusal with a body: a plain refusal here
            await send(WsClose(id=frame.id, code=1008,
                               reason=f"refused: HTTP {message.get('status', 403)}"))

    try:
        await app(scope, receive, asgi_send)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not closed:
            closed = True
            await send(WsClose(id=frame.id, code=1011, reason=f"{type(exc).__name__}: {exc}"[:120]))
        return
    if not closed:
        await send(WsClose(id=frame.id, code=1000))


@asynccontextmanager
async def lifespan(app) -> AsyncIterator[None]:
    """Run *app*'s ASGI lifespan around the block: startup, then shutdown.

    No server runs the app here, so nobody else would send these events — and
    the platform's app starts its job collector, its pack catalogue and its
    panels on startup, and stops them on shutdown.
    """
    inbox: asyncio.Queue = asyncio.Queue()
    outbox: asyncio.Queue = asyncio.Queue()
    scope = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}
    task = asyncio.create_task(app(scope, inbox.get, outbox.put))
    await inbox.put({"type": "lifespan.startup"})
    started = await outbox.get()
    if started["type"] == "lifespan.startup.failed":
        await asyncio.gather(task, return_exceptions=True)
        raise RuntimeError(f"the app failed to start: {started.get('message', '')}")
    log.info("app started")
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        try:
            await asyncio.wait_for(outbox.get(), 30)
        finally:
            await asyncio.gather(task, return_exceptions=True)
            log.info("app stopped")
