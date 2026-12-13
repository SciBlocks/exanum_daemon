"""`exanum-daemon key …`: set a secret where the daemon runs, never in a browser.

documentation/design/thin-server.md §7. Behind the relay a browser's requests go
through the server, which can read them; a key typed into a web page would be
the one thing this design keeps off the server, handed to it. So the daemon
refuses keys over HTTP and they are set here, on the user's terminal, into the
same store the daemon reads at each call — no restart needed.

The grammar and the store's layout are the platform's
(`platform_backend.stores.local_keys`); this is only the command line.
"""

from __future__ import annotations

import getpass
import sys

from . import state


def _context():
    try:
        from platform_backend.core.config import Settings
        from platform_backend.stores import local_keys
    except ImportError:
        raise SystemExit("the platform is not installed beside this daemon "
                         "(platform_backend): there is no key store to write to")
    recorded = state.read()
    settings = Settings(secrets_root=recorded["secrets_root"],
                        execution_root=recorded["execution_root"])
    return local_keys, settings, recorded["owner"]


def _read_value(spec: str, from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    prompt = (f"API key or password for {spec}: " if spec.startswith("haps:")
              else f"value of {spec}: ")
    return getpass.getpass(prompt)


def set_(spec: str, from_stdin: bool = False) -> int:
    local_keys, settings, owner = _context()
    try:
        local_keys.parse(spec)
        value = _read_value(spec, from_stdin)
        warnings = local_keys.set_key(settings, owner, spec, value)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for w in warnings:
        print(f"note: {w}", file=sys.stderr)
    print(f"{spec}: set for {owner}")
    return 0


def unset(spec: str) -> int:
    local_keys, settings, owner = _context()
    try:
        local_keys.unset_key(settings, owner, spec)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"{spec}: removed for {owner}")
    return 0


def list_() -> int:
    local_keys, settings, owner = _context()
    rows = local_keys.list_keys(settings, owner)
    if not rows:
        print(f"no target declared and no key set for {owner}")
    for spec, is_set in rows:
        print(f"{'set   ' if is_set else 'no key'}  {spec}")
    return 0
