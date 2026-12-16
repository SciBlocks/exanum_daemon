"""docker-ctrl and gateway-node, started and kept alive by the daemon.

On a development machine `scripts/dev.sh` starts them. An installed daemon has
nobody to do it, and a terminal is useless without them, so `exanum-daemon run`
starts both, restarts one that dies (with backoff, so a broken install does not
spin), and stops them when it stops. Their output goes to the daemon's log,
one prefixed line at a time — under systemd, that is the journal.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

#: How long a child may take to stop after SIGTERM before it is killed.
STOP_TIMEOUT_S = 10.0


@dataclass
class Child:
    name: str
    argv: list[str]
    cwd: Path
    env: dict[str, str] = field(default_factory=dict)
    min_backoff: float = 1.0
    max_backoff: float = 60.0
    #: A run shorter than this counts as a crash for the backoff.
    healthy_after_s: float = 30.0
    process: asyncio.subprocess.Process | None = None
    starts: int = 0


async def _pipe(child: Child, stream: asyncio.StreamReader) -> None:
    while line := await stream.readline():
        log.info("[%s] %s", child.name, line.decode(errors="replace").rstrip())


async def _keep(child: Child, stopping: asyncio.Event) -> None:
    delay = child.min_backoff
    loop = asyncio.get_running_loop()
    while not stopping.is_set():
        started = loop.time()
        try:
            child.process = await asyncio.create_subprocess_exec(
                *child.argv, cwd=child.cwd, env={**os.environ, **child.env},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                # Its own process group: a Ctrl-C in the daemon's terminal must
                # reach the daemon, which then stops its children in order.
                start_new_session=True,
            )
        except OSError as exc:
            log.error("cannot start %s (%s): %s", child.name, child.argv[0], exc)
        else:
            child.starts += 1
            log.info("%s started (pid %d)", child.name, child.process.pid)
            assert child.process.stdout is not None
            await asyncio.gather(_pipe(child, child.process.stdout), child.process.wait())
            if stopping.is_set():
                return
            log.warning("%s exited with %s", child.name, child.process.returncode)
        if loop.time() - started >= child.healthy_after_s:
            delay = child.min_backoff
        log.info("restarting %s in %.0f s", child.name, delay)
        try:
            await asyncio.wait_for(stopping.wait(), delay)
        except asyncio.TimeoutError:
            pass
        delay = min(delay * 2, child.max_backoff)


async def _stop(child: Child) -> None:
    process = child.process
    if process is None or process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), STOP_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.warning("%s did not stop in %.0f s: killed", child.name, STOP_TIMEOUT_S)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
    log.info("%s stopped", child.name)


@asynccontextmanager
async def supervise(children: list[Child]) -> AsyncIterator[list[Child]]:
    """Keep *children* running for the duration of the block, then stop them."""
    stopping = asyncio.Event()
    tasks = [asyncio.create_task(_keep(child, stopping)) for child in children]
    try:
        yield children
    finally:
        stopping.set()
        await asyncio.gather(*(_stop(child) for child in children), return_exceptions=True)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def runner_children(config: dict, env: dict[str, str], secret: str) -> list[Child]:
    """docker-ctrl and gateway-node of the installed platform, on the configured ports."""
    from .layout import DEFAULT_DOCKER_CTRL_PORT, DEFAULT_GATEWAY_PORT

    platform = Path(config["platform"])
    ctrl_port = int(config.get("docker_ctrl_port", DEFAULT_DOCKER_CTRL_PORT))
    gateway_port = int(config.get("gateway_port", DEFAULT_GATEWAY_PORT))
    path = {"PATH": config["path"]} if config.get("path") else {}
    python = platform / ".venv" / "bin" / "python"
    return [
        Child(
            name="docker-ctrl",
            # uvicorn directly: the package's own entry point runs with
            # reload=True, a development convenience that watches files.
            argv=[str(python), "-m", "uvicorn", "docker_ctrl.main:app",
                  "--host", "127.0.0.1", "--port", str(ctrl_port)],
            cwd=platform / "agent-runner" / "docker-ctrl",
            env={**path, **{k: v for k, v in env.items() if k.startswith("RUNNER_")}},
        ),
        Child(
            name="gateway-node",
            argv=[str(platform / "agent-runner" / "gateway-node" / "node_modules" / ".bin" / "tsx"),
                  "src/server.ts"],
            cwd=platform / "agent-runner" / "gateway-node",
            env={**path,
                 "GATEWAY_PORT": str(gateway_port),
                 "DOCKER_CTRL_URL": f"http://127.0.0.1:{ctrl_port}",
                 "GATEWAY_LOCAL_SECRET": secret,
                 # Only this daemon may open a terminal: no browser token is
                 # ever accepted by a gateway the browser cannot reach anyway.
                 "GATEWAY_LOCAL_ONLY": "1"},
        ),
    ]
