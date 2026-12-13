"""One relayed request, served by an ASGI app, answered as frames.

The daemon runs the app IN PROCESS: a `Request` frame becomes an ASGI call, and
what the app sends becomes `Response`, `Chunk`s and `End`. No TCP port is opened
on the user's machine, and a streamed answer (the chat's SSE) is relayed as it
is produced — each `http.response.body` message is one `Chunk`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from exanum_relay import Body, Chunk, End, Error, Request, Response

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
