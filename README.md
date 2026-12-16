# exanum-daemon

The part of the exanum platform that runs **on your machine**: your agents, the
packs you install, your files, your model's key, your HAPS credentials. It dials
out to an exanum server and answers the requests that server relays from your
browser. Nothing of yours — a key, a pack, a file — is kept on the server.

The design is `documentation/design/thin-server.md` in
[exanum_core](https://github.com/SciBlocks/exanum_core) (branch `thin-server`).

## Install it on your machine

`exanum-daemon setup`, then `exanum-daemon service install`: see
[docs/user-guide.md](docs/user-guide.md), written for the person running the
daemon rather than for its developers.

## Status

Steps 1–6 of the migration. The daemon connects, stays connected
(reconnecting with backoff), serves the one user the server names, and — with
exanum's `platform_backend` installed beside it — runs the whole platform for
that user: the head agent, the packs, the workspace, the HAPS jobs, the
terminals. Installed with `setup`, it also starts docker-ctrl and the
terminals' gateway itself, and runs as a systemd user service.

## Try it

From an exanum_core checkout on the `thin-server` branch, with this repository
cloned beside it:

```bash
EXANUM_THIN=1 ./scripts/dev.sh
```

starts the thin server on :8000 and this daemon. The browser talks to the
server only; `/api/daemon/status` says whether your daemon is connected. A
second daemon of the same user replaces the first, which then stops rather than
fight for the slot.

## Signing in

Against a server in `mock` mode there is nothing to do: the daemon takes the
server's development token. Against Keycloak, sign the daemon in once:

```bash
exanum-daemon login http://127.0.0.1:8000
```

It prints an address and a short code; approve it in any browser where you
can sign in, and the daemon keeps a refresh token (`offline_access`, mode 0600,
in `$XDG_CONFIG_HOME/exanum-daemon/credentials.json`) from which it takes a
fresh access token at each connection. A daemon started before the sign-in
waits for it and connects by itself. `exanum-daemon logout <server>` forgets it.

## Terminals and web environments

The Terminal page's shells and the web environments (JupyterLab) run in
containers on this machine, behind docker-ctrl and gateway-node. Their
WebSockets reach this daemon through the server like any request, and the
daemon opens the real connection to the local gateway. The browser's token
stays on the server: the daemon proves itself to its gateway with a secret the
two share (`PLATFORM_GATEWAY_LOCAL_SECRET` here, `GATEWAY_LOCAL_SECRET` for the
gateway), which `scripts/dev.sh` draws at each start. Without it, terminals and
web environments are refused; everything else works.

## Keys are set here, never in the browser

Behind the relay, everything a browser sends goes through the server. Keys are
the one thing kept off it, so the daemon refuses a key sent over HTTP, and the
web pages show the command to type instead:

```bash
exanum-daemon key set haps:<target>                 # a HAPS target's API key or password
exanum-daemon key set tool:<tool_id>:<ENV_NAME>     # a catalogue tool's API key
exanum-daemon key list                              # which are set, never their values
exanum-daemon key unset haps:<target>
```

The value is read from the terminal (`--stdin` to pipe it). It goes into the
daemon's own store, read at each call: no restart. The command finds that
store through the state file the daemon writes when it starts
(`$XDG_STATE_HOME/exanum-daemon/daemon.json`, or `$EXANUM_DAEMON_STATE`), so
start the daemon once before setting a key.

## Development

```bash
uv sync
uv run python -m pytest -q
```

MIT licence.
