"""`exanum-daemon connect <server>`: connect this machine to an exanum server.

`exanum-daemon setup|run|service`: the INSTALLED daemon — the platform fetched
and installed once, its stores under the XDG directories, docker-ctrl and the
gateway started by the daemon itself, a systemd user service (layout.py).

`exanum-daemon login|logout <server>`: its sign-in (device code, Keycloak).
`exanum-daemon key set|unset|list`: the secrets it uses, set on this machine.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets
import signal

import httpx

from . import layout, signin
from .app import APP_ENV, build_app, platform_available
from .client import Daemon

TOKEN_ENV = "EXANUM_DAEMON_TOKEN"


def token_source(server: str, explicit: str | None):
    """Where the daemon's bearer token comes from, asked again at each connection.

    An explicit token (`--token`, or $EXANUM_DAEMON_TOKEN) first. Then the
    sign-in `exanum-daemon login` stored for this server, traded for a fresh
    access token each time. Otherwise the server's development token, which a
    server in `mock` mode hands out.
    """
    async def get() -> str:
        token = explicit or os.environ.get(TOKEN_ENV)
        if token:
            return token
        async with httpx.AsyncClient(timeout=10) as client:
            token = await signin.access_token(server, client)
            if token:
                return token
            # A daemon's token: the relay refuses the page's (R11).
            r = await client.get(server.rstrip("/") + "/auth/dev-token",
                                 params={"client": "daemon"})
            r.raise_for_status()
            body = r.json()
        if not body.get("token"):
            raise signin.SignInRequired(
                f"{server} signs in with Keycloak: run `exanum-daemon login {server}` "
                f"first (or pass --token, or set {TOKEN_ENV})")
        return body["token"]
    return get


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="exanum-daemon")
    sub = parser.add_subparsers(dest="command", required=True)
    connect = sub.add_parser("connect", help="connect this machine to an exanum server")
    connect.add_argument("server", help="the server's address, e.g. http://127.0.0.1:8000")
    connect.add_argument("--token", help=f"bearer token (default: ${TOKEN_ENV}, "
                                         "else the server's development token)")
    connect.add_argument("-v", "--verbose", action="store_true")

    setup = sub.add_parser("setup", help="install (or upgrade) the platform this daemon runs")
    setup.add_argument("--server", help="the server to connect to, remembered for `run` "
                                        "and the service")
    setup.add_argument("--ref", default=layout.DEFAULT_REF,
                       help=f"exanum_core branch or tag (default: {layout.DEFAULT_REF})")
    setup.add_argument("--daemon-ref", default=layout.DEFAULT_REF,
                       help=f"exanum_daemon branch or tag (default: {layout.DEFAULT_REF})")
    setup.add_argument("--model", default=layout.DEFAULT_MODEL,
                       help="the model, written once into server_config.yaml "
                            f"(default: {layout.DEFAULT_MODEL})")
    setup.add_argument("--no-image", action="store_true",
                       help="do not build the terminal image when it is missing")
    setup.add_argument("--force", action="store_true",
                       help="replace an ~/.local/bin/exanum-daemon that is not this install's")

    run = sub.add_parser("run", help="run the installed daemon: the terminals' runner, "
                                     "then the connection to the server")
    run.add_argument("server", nargs="?", help="default: the one `setup --server` remembered")
    run.add_argument("--no-runner", action="store_true",
                     help="do not start docker-ctrl and gateway-node (no terminals)")
    run.add_argument("-v", "--verbose", action="store_true")

    service = sub.add_parser("service", help="the daemon as a systemd user service")
    service_sub = service.add_subparsers(dest="service_command", required=True)
    service_install = service_sub.add_parser("install", help="write the unit, enable and start it")
    service_install.add_argument("--no-start", action="store_true",
                                 help="only write the unit file")
    service_sub.add_parser("uninstall", help="stop, disable and remove the unit")

    login = sub.add_parser("login", help="sign this daemon in to a server (device code)")
    login.add_argument("server")
    logout = sub.add_parser("logout", help="forget this daemon's sign-in to a server")
    logout.add_argument("server")

    key = sub.add_parser("key", help="set a secret on this machine (never in the browser)")
    key_sub = key.add_subparsers(dest="key_command", required=True)
    key_set = key_sub.add_parser("set", help="haps:<target> or tool:<tool_id>:<ENV_NAME>; "
                                             "the value is read from the terminal")
    key_set.add_argument("spec")
    key_set.add_argument("--stdin", action="store_true",
                         help="read the value from standard input (one line)")
    key_unset = key_sub.add_parser("unset", help="remove a secret")
    key_unset.add_argument("spec")
    key_sub.add_parser("list", help="which keys are set (never their values)")
    args = parser.parse_args(argv)

    if args.command == "login":
        async def _login():
            async with httpx.AsyncClient(timeout=15) as client:
                await signin.device_login(args.server, client)
        try:
            asyncio.run(_login())
        except KeyboardInterrupt:
            raise SystemExit(130)
        return
    if args.command == "logout":
        print("signed out" if signin.forget(args.server) else "was not signed in")
        return

    if args.command == "setup":
        from .install import setup as do_setup
        do_setup(ref=args.ref, daemon_ref=args.daemon_ref, server=args.server, model=args.model,
                 build_image=not args.no_image, force=args.force)
        return

    if args.command == "service":
        from . import service as svc
        if args.service_command == "install":
            svc.install(start=not args.no_start)
        else:
            print("removed" if svc.uninstall() else "was not installed")
        return

    if args.command == "key":
        from . import keys
        if args.key_command == "set":
            raise SystemExit(keys.set_(args.spec, args.stdin))
        if args.key_command == "unset":
            raise SystemExit(keys.unset(args.spec))
        raise SystemExit(keys.list_())

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "run":
        _serve_forever(run_installed(args.server, runner=not args.no_runner))
        return
    daemon = Daemon(args.server, token_source(args.server, args.token), build_app)
    _serve_forever(daemon.run_forever())


def _serve_forever(main) -> None:
    # SIGTERM (a supervisor, a script's `kill`) stops the daemon like Ctrl-C:
    # the app's shutdown must run, or the panels it started outlive it.
    def _terminate(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _terminate)
    try:
        asyncio.run(main)
    except KeyboardInterrupt:
        pass


async def run_installed(server: str | None, *, runner: bool) -> None:
    """The installed daemon: its stores, its runner, then the server."""
    from .runner import runner_children, supervise

    config = layout.read_config()
    server = server or config.get("server")
    if not server:
        raise SystemExit("which server? `exanum-daemon run <server>`, or remember one "
                         "with `exanum-daemon setup --server <server>`")
    if not platform_available():
        raise SystemExit(f"the platform is not installed in this environment: run "
                         f"{layout.bin_link()}, the command `setup` installed")
    env = layout.platform_env(config)
    layout.make_stores(env)
    # Paths only: where the stores are. Read by the app's settings, as they
    # are from scripts/dev.sh on a development machine.
    os.environ.update(env)
    os.environ[APP_ENV] = "platform"           # a missing platform must fail, not ping
    # The daemon's proof to its own gateway, drawn afresh at each start.
    secret = secrets.token_hex(32)
    os.environ["PLATFORM_GATEWAY_LOCAL_SECRET"] = secret
    children = runner_children(config, env, secret) if runner else []
    daemon = Daemon(server, token_source(server, None), build_app)
    async with supervise(children):
        await daemon.run_forever()


if __name__ == "__main__":
    main()
