# exanum-daemon

The part of the exanum platform that runs **on your machine**: your agents, the
packs you install, your files, your model's key, your HAPS credentials. It dials
out to an exanum server and answers the requests that server relays from your
browser. Nothing of yours — a key, a pack, a file — is kept on the server.

The design is `documentation/design/thin-server.md` in
[exanum_core](https://github.com/SciBlocks/exanum_core) (branch `thin-server`).

## Status

Step 1 of the migration: the connection. The daemon connects, stays connected
(reconnecting with backoff), serves the one user the server names, and answers
one route, `/daemon/ping`. Your agents move here in step 2.

## Try it

With an exanum server running on the `thin-server` branch, in `mock` sign-in:

```bash
uv sync
uv run exanum-daemon connect http://127.0.0.1:8000
```

then, in the browser's session (or with its token):

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/daemon/ping
# {"pong":true,"daemon":"0.1.0","user":"devuser"}
```

`/daemon/status` says whether your daemon is connected. A second daemon of the
same user replaces the first, which then stops rather than fight for the slot.

## Development

```bash
uv sync
uv run python -m pytest -q
```

MIT licence.
