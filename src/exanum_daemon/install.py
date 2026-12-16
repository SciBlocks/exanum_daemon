"""`exanum-daemon setup`: install the platform the daemon runs, on the user's machine.

The daemon is light; what it RUNS is not. It answers the browser from the
platform's own app — the head agent, the packs, the stores — which lives in
exanum_core with data the app reads by path (system_packs/, agent-runner/) and
packages installed with --no-deps (see its scripts/dev-install.sh). So this
does what a developer does, once, in a place the user never has to look at:

1. fetch exanum_core at a ref into $XDG_DATA_HOME/exanum-daemon/platform;
2. install it with its own script, on the published versions only — which
   also installs this daemon, at `daemon_ref`, into that environment;
3. install gateway-node's packages, and build the terminal's image if Docker
   is there and the image is not;
4. write the configuration (never a key), and link
   ~/.local/bin/exanum-daemon to the daemon in that environment.

Run it again to upgrade: the platform is replaced, the user's data is not.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from collections.abc import Callable
from pathlib import Path

from . import layout

Run = Callable[..., subprocess.CompletedProcess]

SHELL_IMAGE = "bigdft-platform-user:0.1"


def _need(tool: str, hint: str) -> str:
    found = shutil.which(tool)
    if not found:
        raise SystemExit(f"`{tool}` not found: {hint}")
    return found


def _say(text: str) -> None:
    print(text, flush=True)


def fetch_platform(platform: Path, ref: str, run: Run) -> None:
    if (platform / ".git").is_dir():
        _say(f"→ updating the platform to {ref}")
        run(["git", "-C", str(platform), "fetch", "--depth", "1", "origin", ref], check=True)
        run(["git", "-C", str(platform), "checkout", "--force", "--detach", "FETCH_HEAD"],
            check=True)
    else:
        _say(f"→ fetching the platform ({layout.CORE_URL}, {ref})")
        platform.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--depth", "1", "--branch", ref, layout.CORE_URL, str(platform)],
            check=True)


def install_platform(platform: Path, daemon_ref: str, run: Run) -> None:
    _say("→ installing the platform and its daemon (a few minutes the first time)")
    # The platform's environment is its own (platform/.venv), whatever the
    # caller's is: `uvx` runs this from a tool environment of its own.
    env = {k: v for k, v in os.environ.items()
           if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_NO_SYNC")}
    run(["./scripts/dev-install.sh"], cwd=platform, check=True,
        env={**env, "EXANUM_PUBLISHED_ONLY": "1", "EXANUM_DAEMON_REF": daemon_ref})
    _say("→ installing gateway-node (the terminals)")
    run(["npm", "ci", "--no-audit", "--no-fund"], cwd=platform / "agent-runner" / "gateway-node",
        check=True)


def shell_image(platform: Path, build: bool, run: Run) -> str:
    if not shutil.which("docker"):
        return "Docker not found: terminals and web environments will be unavailable."
    present = run(["docker", "image", "inspect", SHELL_IMAGE],
                  capture_output=True).returncode == 0
    if present:
        return f"terminal image {SHELL_IMAGE}: present"
    if not build:
        return (f"terminal image {SHELL_IMAGE} missing: build it with "
                f"{platform / 'container-image' / 'build.sh'}")
    _say(f"→ building the terminal image {SHELL_IMAGE}")
    run([str(platform / "container-image" / "build.sh")], check=True)
    return f"terminal image {SHELL_IMAGE}: built"


def write_user_config(model: str) -> list[str]:
    """The model and the key file, created once and never overwritten."""
    written = []
    cfg = layout.server_config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    if not cfg.exists():
        cfg.write_text(textwrap.dedent(f"""\
            # The model your agents run on. `anthropic/<model>` calls the
            # Anthropic API directly, with ANTHROPIC_API_KEY from the env file.
            slapsci_server:
              base_url: ""
              api_key: ""
              model: "{model}"
            chat: {{}}
            """), encoding="utf-8")
        written.append(str(cfg))
    env = layout.env_file()
    if not env.exists():
        env.write_text(textwrap.dedent("""\
            # The environment of `exanum-daemon run` under systemd (read by the
            # service only). Put the model's key here, one line, then restart:
            #   ANTHROPIC_API_KEY=sk-ant-...
            """), encoding="utf-8")
        written.append(str(env))
    env.chmod(0o600)
    return written


def link_command(platform: Path, force: bool) -> Path:
    target = platform / ".venv" / "bin" / "exanum-daemon"
    link = layout.bin_link()
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        ours = link.is_symlink() and Path(os.readlink(link)) == target
        if not ours and not force:
            raise SystemExit(f"{link} exists and is not this installation's: remove it, "
                             "or pass --force to replace it")
        link.unlink()
    link.symlink_to(target)
    return link


def setup(*, ref: str, daemon_ref: str, server: str | None, model: str,
          build_image: bool, force: bool, run: Run = subprocess.run) -> dict:
    _need("git", "install git")
    _need("uv", "install uv: https://docs.astral.sh/uv/")
    _need("npm", "install Node.js 20 or later (it runs the terminals' gateway)")

    platform = layout.platform_dir()
    fetch_platform(platform, ref, run)
    install_platform(platform, daemon_ref, run)
    image = shell_image(platform, build_image, run)

    previous = {}
    if layout.config_path().is_file():
        previous = layout.read_config()
    config = {
        **previous,
        "platform": str(platform),
        "ref": ref,
        "daemon_ref": daemon_ref,
        # The service runs with systemd's minimal PATH, which finds neither a
        # Node.js installed by nvm nor uv: keep the one setup found them with.
        "path": os.environ.get("PATH", ""),
    }
    if server:
        config["server"] = server
    config.setdefault("docker_ctrl_port", layout.DEFAULT_DOCKER_CTRL_PORT)
    config.setdefault("gateway_port", layout.DEFAULT_GATEWAY_PORT)
    layout.write_config(config)
    written = write_user_config(model)
    link = link_command(platform, force)

    on_path = str(link.parent) in os.environ.get("PATH", "").split(os.pathsep)
    _say("")
    _say(f"installed: {link} -> {platform / '.venv' / 'bin' / 'exanum-daemon'}")
    _say(image)
    for path in written:
        _say(f"written: {path}")
    if not on_path:
        _say(f"note: {link.parent} is not on your PATH; add it, or call {link}")
    srv = config.get("server") or "<server>"
    run_cmd = "exanum-daemon run" if config.get("server") else f"exanum-daemon run {srv}"
    _say(textwrap.dedent(f"""
        next:
          1. your model's key: in {layout.env_file()} for the service
             (see the comment in it); exported in your shell for a terminal run
          2. exanum-daemon login {srv}   (only if the server signs in with Keycloak)
          3. {run_cmd}   (in this terminal), or
             exanum-daemon service install   (in the background, at every login)
        """))
    return config
