"""The daemon against a stand-in server speaking the frames."""

import asyncio

import httpx
import websockets
from exanum_relay import (Body, Chunk, End, Error, Hello, Renew, Renewed, Request, Response,
                          Waiting, decode, encode)

from exanum_daemon.app import ping_app as build_app
from exanum_daemon.client import REFUSED, REPLACED, Daemon, ws_url


async def _token() -> str:
    return "t"


async def _collect(ws, rid):
    frames = []
    while True:
        f = decode(await asyncio.wait_for(ws.recv(), 5))
        if getattr(f, "id", None) == rid:
            frames.append(f)
            if isinstance(f, (End, Error)):
                return frames


def test_the_websocket_address_follows_the_server_s_scheme():
    assert ws_url("http://h:8000") == "ws://h:8000/daemon/connect"
    assert ws_url("https://exanum.example.org/") == "wss://exanum.example.org/daemon/connect"


async def test_it_serves_its_owner_refuses_others_and_stops_when_replaced():
    results = {}
    headers = {}

    async def server(ws):
        headers["auth"] = ws.request.headers.get("Authorization")
        await ws.send(encode(Hello(user="alice")))
        await ws.send(encode(Request(id="1", user="alice", method="GET", path="/daemon/ping")))
        results["mine"] = await _collect(ws, "1")
        await ws.send(encode(Request(id="2", user="bob", method="GET", path="/daemon/ping")))
        results["other"] = await _collect(ws, "2")
        await ws.close(code=REPLACED, reason="replaced")

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", _token, build_app, min_backoff=0.05)
        await asyncio.wait_for(daemon.run_forever(), 10)   # returns: replaced

    assert headers["auth"] == "Bearer t"
    response, *chunks, end = results["mine"]
    assert isinstance(response, Response) and response.status == 200
    assert b'"user":"alice"' in b"".join(c.body.raw() for c in chunks)
    assert isinstance(end, End)
    (refusal,) = results["other"]
    assert isinstance(refusal, Error) and "serves alice" in refusal.reason


async def test_it_reconnects_after_a_drop():
    connections = []

    async def server(ws):
        connections.append(ws)
        await ws.send(encode(Hello(user="alice")))
        if len(connections) == 1:
            await ws.close()                     # an ordinary drop
            return
        await ws.close(code=REPLACED)            # second time: end the test

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", _token, build_app, min_backoff=0.05)
        await asyncio.wait_for(daemon.run_forever(), 10)
    assert len(connections) == 2


async def test_a_server_down_while_fetching_the_token_is_retried():
    attempts = []

    async def flaky_token() -> str:
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ConnectError("All connection attempts failed")
        return "t"

    async def server(ws):
        await ws.send(encode(Hello(user="alice")))
        await ws.close(code=REPLACED)

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", flaky_token, build_app, min_backoff=0.05)
        await asyncio.wait_for(daemon.run_forever(), 10)
    assert len(attempts) == 2


async def test_the_app_and_its_lifespan_outlive_a_reconnection():
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from exanum_daemon.app import Served

    events, built, connections = [], [], []

    @asynccontextmanager
    async def life(app):
        events.append("startup")
        yield
        events.append("shutdown")

    def factory(owner):
        built.append(owner)
        return Served(asgi=FastAPI(lifespan=life), run_lifespan=True)

    async def server(ws):
        connections.append(ws)
        await ws.send(encode(Hello(user="alice")))
        await ws.close(code=1000 if len(connections) == 1 else REPLACED)

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", _token, factory, min_backoff=0.05)
        await asyncio.wait_for(daemon.run_forever(), 10)

    assert len(connections) == 2
    assert built == ["alice"], "rebuilt on reconnection: the agents would restart"
    assert events == ["startup", "shutdown"]


async def test_a_daemon_not_yet_signed_in_waits_for_the_sign_in():
    from exanum_daemon.signin import SignInRequired

    attempts, connections = [], []

    async def token():
        attempts.append(1)
        if len(attempts) < 3:
            raise SignInRequired("run `exanum-daemon login …` first")
        return "t"

    async def server(ws):
        connections.append(ws)
        await ws.send(encode(Hello(user="alice")))
        await ws.close(code=REPLACED)

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", token, build_app,
                        min_backoff=0.01, max_backoff=0.05)
        await asyncio.wait_for(daemon.run_forever(), 10)

    assert len(attempts) == 3 and len(connections) == 1


async def test_a_socket_reaches_the_app_and_one_for_somebody_else_is_refused():
    from exanum_relay import WsAccept, WsClose, WsData, WsOpen
    from fastapi import FastAPI, WebSocket

    app = FastAPI()

    @app.websocket("/pty/s1")
    async def pty(socket: WebSocket):
        await socket.accept()
        while True:
            text = await socket.receive_text()
            await socket.send_text(f"echo {text}")

    seen: dict = {}

    async def next_for(ws, sid):
        while True:
            f = decode(await asyncio.wait_for(ws.recv(), 5))
            if getattr(f, "id", None) == sid:
                return f

    async def server(ws):
        await ws.send(encode(Hello(user="alice")))
        await ws.send(encode(WsOpen(id="s1", user="alice", path="/pty/s1")))
        seen["accept"] = await next_for(ws, "s1")
        await ws.send(encode(WsData(id="s1", text="ls")))
        seen["data"] = await next_for(ws, "s1")
        await ws.send(encode(WsOpen(id="s2", user="bob", path="/pty/s1")))
        seen["refusal"] = await next_for(ws, "s2")
        await ws.send(encode(WsClose(id="s1")))
        await ws.close(code=REPLACED, reason="replaced")

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", _token, lambda owner: app, min_backoff=0.05)
        await asyncio.wait_for(daemon.run_forever(), 10)

    assert isinstance(seen["accept"], WsAccept)
    assert seen["data"] == WsData(id="s1", text="echo ls")
    assert isinstance(seen["refusal"], WsClose) and "serves alice" in seen["refusal"].reason


# ── Who may hold the link (exanum_core documentation/security, R11) ──────────


async def test_it_says_which_installation_and_host_it_is():
    from exanum_daemon import signin
    seen = {}

    async def server(ws):
        seen["id"] = ws.request.headers.get("X-Exanum-Daemon-Id")
        seen["host"] = ws.request.headers.get("X-Exanum-Daemon-Host")
        await ws.send(encode(Hello(user="alice")))
        await ws.close(code=REPLACED)

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", _token, build_app, host="lab-42")
        await asyncio.wait_for(daemon.run_forever(), 10)
    first = signin.installation_id()
    assert seen["id"] == first == signin.installation_id()   # kept
    assert seen["host"] == "lab-42"
    path = signin.credentials_path().parent / "installation"
    assert path.stat().st_mode & 0o777 == 0o600


async def test_it_waits_to_be_accepted_then_serves():
    results = {}

    async def server(ws):
        await ws.send(encode(Waiting(reason="another daemon", holder="laptop (1.2.3.4)")))
        await asyncio.sleep(0.3)                # the user thinks it over
        await ws.send(encode(Hello(user="alice")))
        await ws.send(encode(Request(id="1", user="alice", method="GET", path="/daemon/ping")))
        results["mine"] = await _collect(ws, "1")
        await ws.close(code=REPLACED)

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", _token, build_app, installation="i")
        await asyncio.wait_for(daemon.run_forever(), 10)
    assert isinstance(results["mine"][0], Response) and results["mine"][0].status == 200


async def test_a_daemon_refused_by_the_user_stops():
    connections = []

    async def server(ws):
        connections.append(ws)
        await ws.send(encode(Waiting(reason="another daemon")))
        await ws.close(code=REFUSED, reason="refused by the user")

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", _token, build_app,
                        installation="i", min_backoff=0.05)
        await asyncio.wait_for(daemon.run_forever(), 10)   # returns: no reconnection
    assert len(connections) == 1


async def test_it_renews_its_token_before_it_expires():
    issued = []
    renewals = []

    async def token() -> str:
        issued.append(f"t{len(issued)}")
        return issued[-1]

    async def server(ws):
        await ws.send(encode(Hello(user="alice", expires_in=2)))
        frame = decode(await asyncio.wait_for(ws.recv(), 5))
        renewals.append(frame)
        await ws.send(encode(Renewed(expires_in=None)))
        await ws.close(code=REPLACED)

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        daemon = Daemon(f"http://127.0.0.1:{port}", token, build_app, installation="i")
        await asyncio.wait_for(daemon.run_forever(), 10)
    (renewal,) = renewals
    assert isinstance(renewal, Renew) and renewal.token == "t1"   # a FRESH token
