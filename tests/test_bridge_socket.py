"""A relayed WebSocket through an in-process ASGI app, frame by frame."""

import asyncio

from exanum_relay import Body, WsAccept, WsClose, WsData, WsOpen
from fastapi import FastAPI, WebSocket

from exanum_daemon.bridge import serve_socket


def _app() -> FastAPI:
    app = FastAPI()

    @app.websocket("/echo")
    async def echo(socket: WebSocket):
        await socket.accept(subprotocol=(socket.scope["subprotocols"] or [None])[0])
        await socket.send_text(f"hello {socket.query_params.get('who')} "
                               f"from {socket.headers.get('origin')}")
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("text") is not None:
                if message["text"] == "bye":
                    await socket.close(code=4001, reason="asked to")
                    return
                await socket.send_text(message["text"].upper())
            else:
                await socket.send_bytes(message["bytes"][::-1])

    @app.websocket("/refuse")
    async def refuse(socket: WebSocket):
        await socket.close(code=1008, reason="not you")

    @app.websocket("/boom")
    async def boom(socket: WebSocket):
        await socket.accept()
        raise RuntimeError("kaput")

    return app


class _Peer:
    """The server's side: what the daemon sends, and what it is sent."""

    def __init__(self, path: str, **kw) -> None:
        self.out: asyncio.Queue = asyncio.Queue()
        self.inbox: asyncio.Queue = asyncio.Queue()
        frame = WsOpen(id="s1", user="alice", path=path, **kw)
        self.task = asyncio.create_task(serve_socket(_app(), frame, self.out.put, self.inbox))

    async def next(self):
        return await asyncio.wait_for(self.out.get(), 5)


async def test_a_socket_is_accepted_with_its_subprotocol_and_talks_both_ways():
    peer = _Peer("/echo", query="who=alice", headers=[("Origin", "http://page")],
                 subprotocols=["v1.kernel", "v0"])
    assert await peer.next() == WsAccept(id="s1", subprotocol="v1.kernel")
    assert (await peer.next()).text == "hello alice from http://page"
    peer.inbox.put_nowait(WsData(id="s1", text="ls"))
    assert (await peer.next()).text == "LS"
    peer.inbox.put_nowait(WsData(id="s1", data=Body.of(b"\x01\x02")))
    assert (await peer.next()).data.raw() == b"\x02\x01"
    peer.inbox.put_nowait(WsData(id="s1", text="bye"))
    assert await peer.next() == WsClose(id="s1", code=4001, reason="asked to")
    await asyncio.wait_for(peer.task, 5)
    assert peer.out.empty()                     # one close, and nothing after it


async def test_the_server_closing_ends_the_app_without_a_second_close():
    peer = _Peer("/echo")
    await peer.next(), await peer.next()
    peer.inbox.put_nowait(WsClose(id="s1", code=1001))
    await asyncio.wait_for(peer.task, 5)
    assert peer.out.empty()


async def test_a_refusal_before_accept_is_one_close():
    peer = _Peer("/refuse")
    close = await peer.next()
    assert isinstance(close, WsClose) and close.code == 1008
    await asyncio.wait_for(peer.task, 5)


async def test_an_unknown_path_is_refused():
    peer = _Peer("/nowhere")
    assert isinstance(await peer.next(), WsClose)


async def test_an_app_failure_closes_the_socket_with_its_reason():
    peer = _Peer("/boom")
    assert isinstance(await peer.next(), WsAccept)
    close = await peer.next()
    assert close.code == 1011 and "kaput" in close.reason
