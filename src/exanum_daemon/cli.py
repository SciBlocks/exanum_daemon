"""`exanum-daemon connect <server>`: connect this machine to an exanum server.

`exanum-daemon key set|unset|list`: the secrets it uses, set on this machine.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal

import httpx

from .app import build_app
from .client import Daemon

TOKEN_ENV = "EXANUM_DAEMON_TOKEN"


def token_source(server: str, explicit: str | None):
    """Where the daemon's bearer token comes from, asked again at each connection.

    An explicit token (`--token`, or $EXANUM_DAEMON_TOKEN) first. Otherwise the
    server's development token, which a server in `mock` mode hands out; the
    device-flow sign-in against Keycloak replaces this in step 4.
    """
    async def get() -> str:
        token = explicit or os.environ.get(TOKEN_ENV)
        if token:
            return token
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(server.rstrip("/") + "/auth/dev-token")
            r.raise_for_status()
            body = r.json()
        if not body.get("token"):
            raise SystemExit(
                f"{server} gives no development token (it is not in mock mode): "
                f"pass --token or set {TOKEN_ENV}.")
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

    if args.command == "key":
        from . import keys
        if args.key_command == "set":
            raise SystemExit(keys.set_(args.spec, args.stdin))
        if args.key_command == "unset":
            raise SystemExit(keys.unset(args.spec))
        raise SystemExit(keys.list_())

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    daemon = Daemon(args.server, token_source(args.server, args.token), build_app)

    # SIGTERM (a supervisor, a script's `kill`) stops the daemon like Ctrl-C:
    # the app's shutdown must run, or the panels it started outlive it.
    def _terminate(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _terminate)
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
