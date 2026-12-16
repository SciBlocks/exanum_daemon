# Running your exanum daemon

An exanum server gives you the web page and your identity. Everything that is
yours — your conversations, your files, your packs, your keys, your jobs, the
terminals — runs on **your** machine, in this daemon. The daemon connects out
to the server; nothing has to be opened on your machine.

## What you need

- Linux with systemd (for the background service; a terminal run works anywhere)
- [uv](https://docs.astral.sh/uv/) and git
- Node.js 20 or later (it runs the terminals' gateway)
- Docker, for the Terminal page and the web environments (JupyterLab). Without
  it everything else works.
- A few gigabytes of disk for the platform's environment
- The address of your exanum server, and an API key for your model

## Install

```bash
uvx --from git+https://github.com/SciBlocks/exanum_daemon@thin-server \
    exanum-daemon setup --server https://exanum.example.org
```

This fetches the platform, installs it, builds the terminal image if Docker is
there and the image is not, and puts the `exanum-daemon` command in
`~/.local/bin`. It takes a few minutes the first time. Make sure `~/.local/bin`
is on your `PATH`.

Nothing is written outside these directories:

| | |
|---|---|
| `~/.config/exanum-daemon/` | `config.json` (what setup decided), `server_config.yaml` (your model), `env` (your model's key) |
| `~/.local/share/exanum-daemon/platform/` | the platform; replaced by the next `setup` |
| `~/.local/share/exanum-daemon/data/` | your data: workspace, conversations, packs, keys, jobs. Private (mode 700), kept across upgrades |

## Configure

**The model.** `~/.config/exanum-daemon/server_config.yaml` names it
(`--model` at setup chooses the first value). `anthropic/<model>` calls the
Anthropic API directly.

**The model's key.** For the background service, write it into
`~/.config/exanum-daemon/env`, which only you can read:

```
ANTHROPIC_API_KEY=sk-ant-...
```

For a run in a terminal, export it in that shell as usual.

**Sign in**, once, if the server uses Keycloak:

```bash
exanum-daemon login https://exanum.example.org
```

Open the address it prints, sign in, approve. The daemon keeps a refresh token
and signs itself in from then on.

## Start

In the background, at every login:

```bash
exanum-daemon service install
```

To keep it running while you are logged out: `loginctl enable-linger $USER`.

Or in a terminal, to watch it: `exanum-daemon run`.

Then open the server's page in your browser.

## Keys for your execution targets and tools

The web page never takes a key. Where a form used to ask for one, it shows the
command to type instead, on the machine that runs the daemon:

```bash
exanum-daemon key set haps:<target>                # a HAPS target's key or password
exanum-daemon key set tool:<tool_id>:<ENV_NAME>    # a catalogue tool's key
exanum-daemon key list
```

## Upgrade

```bash
exanum-daemon setup
systemctl --user restart exanum-daemon
```

The platform is replaced; your data, your configuration and your keys are not.
`--ref` and `--daemon-ref` pick another branch or a tag.

## When something is wrong

| symptom | where to look |
|---|---|
| the page says your daemon is not connected | `journalctl --user -u exanum-daemon -f`; `systemctl --user status exanum-daemon` |
| the log says "run `exanum-daemon login`" | the server uses Keycloak and this machine is not signed in |
| the agent answers nothing | the model's key: `env` for the service, your shell for `run` |
| the Terminal page shows `[session ended]` | Docker, and the terminal image: `docker image inspect bigdft-platform-user:0.1` |
| "connected … but not admitted" | another installation of your account holds the link: accept this daemon in the page (the banner under the header), or stop the other one |
| "another daemon of … connected: this one stops" | you accepted another daemon in the page |
| "refused from the page" | somebody refused this daemon in the page. If it was not you, end your daemon's sessions in your account page and sign in again |
| the page shows a daemon you do not recognise | somebody holds your daemon's sign-in: end your daemon's sessions in your account page, then `exanum-daemon logout` and `login` on your machine |

## Remove

```bash
exanum-daemon service uninstall
rm -rf ~/.local/share/exanum-daemon/platform ~/.local/bin/exanum-daemon
```

`~/.local/share/exanum-daemon/data` holds your data: delete it only if you mean to.
