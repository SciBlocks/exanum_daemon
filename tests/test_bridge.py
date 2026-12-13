"""A relayed request through an in-process ASGI app, frame by frame."""

import asyncio

from exanum_relay import Body, Chunk, End, Error, Request, Response
from fastapi import FastAPI, Request as HttpRequest
from fastapi.responses import StreamingResponse

from exanum_daemon.bridge import serve


def _app() -> FastAPI:
    app = FastAPI()

    @app.post("/echo")
    async def echo(request: HttpRequest) -> dict:
        return {"body": (await request.body()).decode(), "q": request.url.query,
                "x": request.headers.get("x-test")}

    @app.get("/stream")
    async def stream():
        async def gen():
            yield b"data: 1\n\n"
            yield b"data: 2\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/forever")
    async def forever():
        async def gen():
            while True:
                yield b"."
                await asyncio.sleep(0.05)
        return StreamingResponse(gen())

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaput")

    return app


async def _run(frame: Request) -> list:
    out: list = []

    async def send(f):
        out.append(f)

    await serve(_app(), frame, send)
    return out


def _req(method, path, **kw) -> Request:
    return Request(id="r1", user="alice", method=method, path=path, **kw)


async def test_a_request_and_its_body_reach_the_app():
    out = await _run(_req("POST", "/echo", query="a=1", headers=[("X-Test", "yes")],
                          body=Body.of(b"hello")))
    assert isinstance(out[0], Response) and out[0].status == 200
    assert isinstance(out[-1], End)
    body = b"".join(f.body.raw() for f in out if isinstance(f, Chunk))
    assert body == b'{"body":"hello","q":"a=1","x":"yes"}'


async def test_a_stream_comes_out_as_one_chunk_per_message():
    out = await _run(_req("GET", "/stream"))
    assert [f.body.raw() for f in out if isinstance(f, Chunk)] == [b"data: 1\n\n", b"data: 2\n\n"]


async def test_an_unknown_route_is_the_app_s_404():
    out = await _run(_req("GET", "/nowhere"))
    assert out[0].status == 404 and isinstance(out[-1], End)


async def test_an_app_failure_is_reported_not_swallowed():
    out = await _run(_req("GET", "/boom"))
    assert out[0].status == 500
    assert isinstance(out[-1], Error) and "kaput" in out[-1].reason


async def test_cancelling_stops_a_stream_without_an_end():
    out: list = []

    async def send(f):
        out.append(f)

    task = asyncio.create_task(serve(_app(), _req("GET", "/forever"), send))
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert any(isinstance(f, Chunk) for f in out)
    assert not any(isinstance(f, End) for f in out)
