"""The installed daemon: its layout, `setup` (commands faked), the service."""

import json
import subprocess
from pathlib import Path

import pytest

from exanum_daemon import install, layout, service


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv(layout.CONFIG_ENV, raising=False)
    return tmp_path


def test_every_root_is_absolute(home):
    env = layout.platform_env({"platform": str(home / "p")})
    assert all(Path(v).is_absolute() for v in env.values())
    assert env["PLATFORM_SYSTEM_PACKS_ROOT"] == str(home / "p" / "system_packs")
    # No runner any more: nothing names docker-ctrl or a gateway.
    assert not any(k.startswith("RUNNER_") or "GATEWAY" in k or "DOCKER" in k for k in env)
    # Data stays outside the platform, which the next setup replaces.
    assert not env["PLATFORM_PACKS_ROOT"].startswith(str(home / "p"))

    layout.make_stores(env)
    assert (layout.stores_dir().stat().st_mode & 0o777) == 0o700
    assert Path(env["PLATFORM_SECRETS_ROOT"]).is_dir()


class _Commands:
    """Stands in for subprocess.run: records, and fakes what each command leaves."""

    def __init__(self):
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if argv[:2] == ["git", "clone"]:
            target = Path(argv[-1])
            (target / ".git").mkdir(parents=True)
            (target / ".venv" / "bin").mkdir(parents=True)
            (target / ".venv" / "bin" / "exanum-daemon").write_text("#!/bin/sh\n")
        return subprocess.CompletedProcess(argv, 0)


def test_setup_installs_the_platform_at_its_ref_and_writes_no_key(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setenv("VIRTUAL_ENV", "/somewhere/else")
    run = _Commands()
    config = install.setup(ref="v0.2.0", daemon_ref="v0.2.0", server="https://ex.org",
                           model="anthropic/m", force=False, run=run)

    argvs = [c[0] for c in run.calls]
    assert argvs[0][:5] == ["git", "clone", "--depth", "1", "--branch"] and "v0.2.0" in argvs[0]
    (script, kw), = [c for c in run.calls if c[0] == ["./scripts/dev-install.sh"]]
    assert kw["env"]["EXANUM_PUBLISHED_ONLY"] == "1" and kw["env"]["EXANUM_DAEMON_REF"] == "v0.2.0"
    assert "VIRTUAL_ENV" not in kw["env"]           # the platform's own environment
    assert not any(a[0] in ("npm", "docker") for a in argvs)   # neither Node nor Docker

    saved = json.loads(layout.config_path().read_text())
    assert saved == config and saved["server"] == "https://ex.org" and saved["path"]
    assert 'model: "anthropic/m"' in layout.server_config_path().read_text()
    env_file = layout.env_file()
    assert (env_file.stat().st_mode & 0o777) == 0o600
    assert "=" not in "".join(l for l in env_file.read_text().splitlines() if not l.startswith("#"))
    link = layout.bin_link()
    assert link.is_symlink() and link.resolve() == Path(config["platform"]) / ".venv/bin/exanum-daemon"


def test_running_setup_again_upgrades_in_place_and_keeps_what_the_user_wrote(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    install.setup(ref="a", daemon_ref="a", server="https://ex.org", model="m1",
                  force=False, run=_Commands())
    config = json.loads(layout.config_path().read_text())
    layout.write_config({**config, "docker_ctrl_port": 9001, "gateway_port": 9000})
    layout.env_file().write_text("ANTHROPIC_API_KEY=mine\n")
    run = _Commands()
    config = install.setup(ref="b", daemon_ref="b", server=None, model="m2",
                           force=False, run=run)

    argvs = [c[0] for c in run.calls]
    assert argvs[0][-1] == "b" and argvs[1][-2:] == ["--detach", "FETCH_HEAD"]  # fetch, not clone
    assert "docker_ctrl_port" not in config and "gateway_port" not in config  # the runner's, gone
    assert config["server"] == "https://ex.org"                      # remembered
    assert layout.env_file().read_text() == "ANTHROPIC_API_KEY=mine\n"
    assert 'model: "m1"' in layout.server_config_path().read_text()   # never overwritten


def test_setup_will_not_replace_a_command_it_did_not_install(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    layout.bin_link().parent.mkdir(parents=True)
    layout.bin_link().write_text("somebody else's")
    with pytest.raises(SystemExit, match="--force"):
        install.setup(ref="a", daemon_ref="a", server=None, model="m",
                      force=False, run=_Commands())


def test_setup_says_what_is_missing(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: None if tool == "uv" else "/x")
    with pytest.raises(SystemExit, match="install uv"):
        install.setup(ref="a", daemon_ref="a", server=None, model="m",
                      force=False, run=_Commands())


def test_the_service_runs_the_installed_command_with_the_setup_path(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setenv("PATH", "/home/u/.nvm/bin:/usr/bin")
    install.setup(ref="a", daemon_ref="a", server="https://ex.org", model="m",
                  force=False, run=_Commands())
    monkeypatch.setattr(service.shutil, "which", lambda tool: "/usr/bin/systemctl")
    run = _Commands()
    path = service.install(start=True, run=run)

    text = path.read_text()
    assert path == home / "cfg" / "systemd" / "user" / "exanum-daemon.service"
    assert f"ExecStart={layout.bin_link()} run" in text
    assert "Environment=PATH=/home/u/.nvm/bin:/usr/bin" in text
    assert f"EnvironmentFile=-{layout.env_file()}" in text
    assert "Restart=on-failure" in text
    assert [c[0] for c in run.calls] == [["systemctl", "--user", "daemon-reload"],
                                         ["systemctl", "--user", "enable", "--now",
                                          "exanum-daemon.service"]]
    assert service.uninstall(run=_Commands()) and not path.exists()


def test_the_service_needs_a_server(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    install.setup(ref="a", daemon_ref="a", server=None, model="m",
                  force=False, run=_Commands())
    with pytest.raises(SystemExit, match="--server"):
        service.install(start=False)
