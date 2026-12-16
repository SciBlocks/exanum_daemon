"""Signing a daemon in: the OAuth device flow, against the server's Keycloak.

A daemon may run where there is no browser — a workstation reached by ssh, a
cluster's login node — so it signs in the way a television does: it prints a
short code and an address, the user approves on any device they are already
signed in on, and the daemon polls until they have. It asks for
`offline_access`: the daemon must be able to reconnect days later, after a
sleep or a reboot, without a person typing anything — and an ordinary refresh
token dies with the browser-style session it belongs to (30 minutes idle).

What is kept is the refresh token alone, per server, mode 0600, in the user's
configuration directory. An access token is fetched from it at each connection
and never written down.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
from pathlib import Path

import httpx

CREDENTIALS_ENV = "EXANUM_DAEMON_CREDENTIALS"


class SignInRequired(SystemExit):
    """No usable sign-in for this server: the daemon cannot connect."""


def credentials_path() -> Path:
    explicit = os.environ.get(CREDENTIALS_ENV)
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "exanum-daemon" / "credentials.json"


def installation_id() -> str:
    """This installation's id, drawn once and kept beside the credentials (0600).

    The server uses it to tell a RESTART of this daemon (same id: it replaces
    its previous link at once) from another machine signed in as the same user
    (another id: it waits until the user accepts it in the page). It proves
    nothing about the machine — whoever can read the refresh token next to it
    can read it too — it only spares the user a question at every restart.
    """
    path = credentials_path().parent / "installation"
    try:
        value = path.read_text().strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    value = secrets.token_hex(16)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")
    return value


def _key(server: str) -> str:
    return server.rstrip("/")


def _load_all() -> dict:
    p = credentials_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _save_all(data: dict) -> None:
    p = credentials_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    tmp = p.with_suffix(".tmp")
    # Created 0600 rather than chmod-ed after: the token is never readable by others.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, p)


def stored(server: str) -> dict | None:
    return _load_all().get(_key(server))


def forget(server: str) -> bool:
    data = _load_all()
    if data.pop(_key(server), None) is None:
        return False
    _save_all(data)
    return True


def claims(token: str) -> dict:
    """A token's claims, UNVERIFIED — for printing who signed in, nothing else."""
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


def _endpoint(issuer: str, what: str) -> str:
    return f"{issuer.rstrip('/')}/protocol/openid-connect/{what}"


async def server_config(server: str, client: httpx.AsyncClient) -> dict:
    r = await client.get(_key(server) + "/auth/config")
    r.raise_for_status()
    return r.json()


async def device_login(server: str, client: httpx.AsyncClient, say=None,
                       sleep=asyncio.sleep) -> dict:
    """Run the device flow to the end; store and return the credentials."""
    if say is None:
        # Flushed: the address must be seen at once, even when the output is a
        # pipe or a log file, or the user waits on a prompt nobody shows them.
        def say(text: str) -> None:
            print(text, flush=True)
    cfg = await server_config(server, client)
    if cfg.get("mode") != "keycloak":
        raise SignInRequired(f"{server} does not use Keycloak (mode {cfg.get('mode')!r}): "
                             "there is nothing to sign in to; `connect` uses its "
                             "development token")
    issuer, client_id = cfg["issuer"], cfg["daemon_client_id"]
    r = await client.post(_endpoint(issuer, "auth/device"),
                          data={"client_id": client_id, "scope": "openid offline_access"})
    r.raise_for_status()
    grant = r.json()
    say(f"To connect this daemon, open:\n\n    {grant.get('verification_uri_complete') or grant['verification_uri']}\n\n"
        f"and approve the code {grant['user_code']}. Waiting…")
    interval = int(grant.get("interval", 5))
    while True:
        await sleep(interval)
        r = await client.post(_endpoint(issuer, "token"), data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id, "device_code": grant["device_code"]})
        body = r.json()
        if r.status_code == 200:
            break
        error = body.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        raise SignInRequired(f"sign-in failed: {error or r.status_code} "
                             f"{body.get('error_description', '')}".rstrip())
    record = {"issuer": issuer, "client_id": client_id, "refresh_token": body["refresh_token"]}
    data = _load_all()
    data[_key(server)] = record
    _save_all(data)
    who = claims(body["access_token"])
    say(f"Signed in as {who.get('preferred_username') or who.get('sub')}.")
    return record


#: The exchange in flight, per server. With rotation, a refresh token works
#: ONCE: two exchanges at a time (a renewal racing a reconnection) would spend
#: it twice, and Keycloak then revokes the whole sign-in.
_in_flight: dict[str, asyncio.Task] = {}


async def access_token(server: str, client: httpx.AsyncClient | None = None) -> str | None:
    """A fresh access token from the stored sign-in, or None if there is none.

    One exchange at a time per server, and it runs to its end even if the
    caller is cancelled: a rotated refresh token that came back and was not
    written down is a sign-in lost. Without *client*, the exchange uses its own,
    so that a caller leaving does not close it under the exchange's feet.
    """
    if stored(server) is None:
        return None
    task = _in_flight.get(_key(server))
    if task is None or task.done():
        task = asyncio.ensure_future(_exchange(server, client))
        # Read even when every caller left: its error is then nobody's to raise.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        _in_flight[_key(server)] = task
    try:
        return await asyncio.shield(task)
    except _Invalid as exc:
        raise SignInRequired(str(exc)) from None


class _Invalid(Exception):
    """SignInRequired is a SystemExit, which asyncio will not keep in a task: it
    escapes to the event loop. The exchange raises this, and the caller converts."""


async def _exchange(server: str, client: httpx.AsyncClient | None) -> str:
    if client is None:
        async with httpx.AsyncClient(timeout=15) as own:
            return await _exchange(server, own)
    record = stored(server)
    r = await client.post(_endpoint(record["issuer"], "token"), data={
        "grant_type": "refresh_token", "client_id": record["client_id"],
        "refresh_token": record["refresh_token"]})
    if r.status_code in (400, 401):
        raise _Invalid(f"the sign-in for {server} is no longer valid "
                             f"({r.json().get('error', r.status_code)}): run "
                             f"`exanum-daemon login {server}` again")
    r.raise_for_status()
    body = r.json()
    if body.get("refresh_token") and body["refresh_token"] != record["refresh_token"]:
        data = _load_all()                      # a rotated refresh token replaces the old one
        data[_key(server)] = {**record, "refresh_token": body["refresh_token"]}
        _save_all(data)
    return body["access_token"]


async def revoke(server: str, client: httpx.AsyncClient | None = None) -> bool:
    """End the sign-in AT KEYCLOAK (RFC 7009), not only here. False: none stored.

    Forgetting the local copy alone leaves a refresh token that still works for
    whoever has another copy — the very case where a user signs out on purpose.
    """
    record = stored(server)
    if record is None:
        return False
    if client is None:
        async with httpx.AsyncClient(timeout=15) as own:
            return await revoke(server, own)
    r = await client.post(_endpoint(record["issuer"], "revoke"), data={
        "client_id": record["client_id"], "token": record["refresh_token"],
        "token_type_hint": "refresh_token"})
    r.raise_for_status()
    return True
