"""Where an installed daemon keeps everything, on the user's machine.

A development checkout runs the daemon inside exanum_core, with its stores
wherever `scripts/dev.sh` points them. An INSTALLED daemon (`exanum-daemon
setup`, then `run`) owns a fixed layout instead, under the XDG directories:

    $XDG_CONFIG_HOME/exanum-daemon/   config.json   what `setup` decided
                                      server_config.yaml   the model
                                      env           the model's key (0600, the user's)
    $XDG_DATA_HOME/exanum-daemon/     platform/     exanum_core, at a ref, with its .venv
                                      data/         the user's stores: workspace,
                                                    provenance, packs, keys, jobs…

The platform is CODE, replaced by the next `setup`; `data/` is the user's and
survives it. Keeping them apart is what lets an upgrade be a fresh checkout.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

CONFIG_ENV = "EXANUM_DAEMON_CONFIG"

CORE_URL = "https://github.com/SciBlocks/exanum_core.git"
DEFAULT_REF = "thin-server"
DEFAULT_MODEL = "anthropic/claude-sonnet-5"
DEFAULT_DOCKER_CTRL_PORT = 9001
DEFAULT_GATEWAY_PORT = 9000


def _xdg(name: str, fallback: str) -> Path:
    return Path(os.environ.get(name) or Path.home() / fallback)


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "exanum-daemon"


def data_home() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share") / "exanum-daemon"


def platform_dir() -> Path:
    return data_home() / "platform"


def stores_dir() -> Path:
    return data_home() / "data"


def config_path() -> Path:
    explicit = os.environ.get(CONFIG_ENV)
    return Path(explicit) if explicit else config_dir() / "config.json"


def server_config_path() -> Path:
    return config_dir() / "server_config.yaml"


def env_file() -> Path:
    return config_dir() / "env"


def bin_link() -> Path:
    return Path.home() / ".local" / "bin" / "exanum-daemon"


def read_config() -> dict:
    p = config_path()
    if not p.is_file():
        raise SystemExit(f"no installed daemon here ({p} is missing): run "
                         "`exanum-daemon setup` first")
    return json.loads(p.read_text(encoding="utf-8"))


def write_config(data: dict) -> Path:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def platform_env(config: dict) -> dict[str, str]:
    """The environment the platform's app and docker-ctrl run with, all absolute.

    Every root the platform reads is named here: a root left to its default
    would resolve against whatever directory the service started in.
    """
    platform = Path(config["platform"])
    data = stores_dir()
    ctrl = f"http://127.0.0.1:{config.get('docker_ctrl_port', DEFAULT_DOCKER_CTRL_PORT)}"
    gateway = f"http://127.0.0.1:{config.get('gateway_port', DEFAULT_GATEWAY_PORT)}"
    workspace = data / "workspace"
    env = {
        "PLATFORM_WORKSPACE_ROOT": workspace,
        "PLATFORM_PROVENANCE_ROOT": data / "provenance",
        "PLATFORM_OBJECT_ROOT": data / "objects",
        "PLATFORM_CAPSULE_ROOT": data / "capsules",
        "PLATFORM_PREFERENCES_ROOT": data / "preferences",
        "PLATFORM_SECRETS_ROOT": data / "secrets",
        "PLATFORM_EXECUTION_ROOT": data / "execution",
        "PLATFORM_AUDIT_ROOT": data / "audit",
        "PLATFORM_PACKS_ROOT": data / "packs",
        "PLATFORM_METHODS_ROOT": data / "method_library",
        "PLATFORM_SYSTEM_PACKS_ROOT": platform / "system_packs",
        "PLATFORM_SERVER_CONFIG_PATH": server_config_path(),
        "PLATFORM_AGENT_RUNNER_URL": ctrl,
        "PLATFORM_DOCKER_CTRL_URL": ctrl,
        "PLATFORM_GATEWAY_NODE_URL": gateway,
        # docker-ctrl: the SAME workspace, which it bind-mounts into the
        # containers — what lets an agent hand a file to a terminal.
        "RUNNER_WORKSPACE_ROOT": workspace,
        "RUNNER_DATA_DIR": data / "runner" / "data",
        "RUNNER_PROVENANCE_ROOT": data / "runner" / "provenance",
        "RUNNER_SSH_KEYS_ROOT": data / "runner" / "ssh-keys",
        "RUNNER_APPTAINER_IMAGES_ROOT": data / "runner" / "apptainer-images",
    }
    return {k: str(v) for k, v in env.items()}


def make_stores(env: dict[str, str]) -> None:
    """Create the stores, private to the user: they hold keys and conversations."""
    data = stores_dir()
    data.mkdir(parents=True, exist_ok=True)
    data.chmod(0o700)
    for name, value in env.items():
        if name.endswith(("_ROOT", "_DIR")) and Path(value).is_relative_to(data):
            Path(value).mkdir(parents=True, exist_ok=True)
