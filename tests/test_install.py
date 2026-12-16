"""The installed daemon: its layout, `setup` (commands faked), the service, the runner."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from exanum_daemon import install, layout, service
from exanum_daemon.runner import Child, runner_children, supervise


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv(layout.CONFIG_ENV, raising=False)
    return tmp_path


def test_every_root_is_absolute_and_the_workspace_is_shared_with_docker_ctrl(home):
    env = layout.platform_env({"platform": str(home / "p"), "gateway_port": 9100})
    assert all(Path(v).is_absolute() for k, v in env.items() if not k.endswith("_URL"))
    assert env["PLATFORM_WORKSPACE_ROOT"] == env["RUNNER_WORKSPACE_ROOT"]
    assert env["PLATFORM_SYSTEM_PACKS_ROOT"] == str(home / "p" / "system_packs")
    assert env["PLATFORM_GATEWAY_NODE_URL"] == "http://127.0.0.1:9100"
    assert env["PLATFORM_AGENT_RUNNER_URL"] == env["PLATFORM_DOCKER_CTRL_URL"]
    # Data stays outside the platform, which the next setup replaces.
    assert not env["PLATFORM_PACKS_ROOT"].startswith(str(home / "p"))

    layout.make_stores(env)
    assert (layout.stores_dir().stat().st_mode & 0o777) == 0o700
    assert Path(env["PLATFORM_SECRETS_ROOT"]).is_dir()


class _Commands:
    """Stands in for subprocess.run: records, and fakes what each command leaves."""

    def __init__(self, image_present: bool = True):
        self.calls: list[tuple[list[str], dict]] = []
        self.image_present = image_present

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if argv[:2] == ["git", "clone"]:
            target = Path(argv[-1])
            (target / ".git").mkdir(parents=True)
            (target / ".venv" / "bin").mkdir(parents=True)
            (target / ".venv" / "bin" / "exanum-daemon").write_text("#!/bin/sh\n")
        code = 0 if (argv[:3] != ["docker", "image", "inspect"] or self.image_present) else 1
        return subprocess.CompletedProcess(argv, code)


def test_setup_installs_the_platform_at_its_ref_and_writes_no_key(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setenv("VIRTUAL_ENV", "/somewhere/else")
    run = _Commands()
    config = install.setup(ref="v0.2.0", daemon_ref="v0.2.0", server="https://ex.org",
                           model="anthropic/m", build_image=True, force=False, run=run)

    argvs = [c[0] for c in run.calls]
    assert argvs[0][:5] == ["git", "clone", "--depth", "1", "--branch"] and "v0.2.0" in argvs[0]
    (script, kw), = [c for c in run.calls if c[0] == ["./scripts/dev-install.sh"]]
    assert kw["env"]["EXANUM_PUBLISHED_ONLY"] == "1" and kw["env"]["EXANUM_DAEMON_REF"] == "v0.2.0"
    assert "VIRTUAL_ENV" not in kw["env"]           # the platform's own environment
    assert ["npm", "ci", "--no-audit", "--no-fund"] in argvs
    assert not any("build.sh" in a[0] for a in argvs)  # the image was there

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
                  build_image=False, force=False, run=_Commands())
    layout.env_file().write_text("ANTHROPIC_API_KEY=mine\n")
    run = _Commands(image_present=False)
    config = install.setup(ref="b", daemon_ref="b", server=None, model="m2",
                           build_image=True, force=False, run=run)

    argvs = [c[0] for c in run.calls]
    assert argvs[0][-1] == "b" and argvs[1][-2:] == ["--detach", "FETCH_HEAD"]  # fetch, not clone
    assert any(a[0].endswith("container-image/build.sh") for a in argvs)
    assert config["server"] == "https://ex.org"                      # remembered
    assert layout.env_file().read_text() == "ANTHROPIC_API_KEY=mine\n"
    assert 'model: "m1"' in layout.server_config_path().read_text()   # never overwritten


def test_setup_will_not_replace_a_command_it_did_not_install(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    layout.bin_link().parent.mkdir(parents=True)
    layout.bin_link().write_text("somebody else's")
    with pytest.raises(SystemExit, match="--force"):
        install.setup(ref="a", daemon_ref="a", server=None, model="m", build_image=False,
                      force=False, run=_Commands())


def test_setup_says_what_is_missing(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: None if tool == "npm" else "/x")
    with pytest.raises(SystemExit, match="Node.js"):
        install.setup(ref="a", daemon_ref="a", server=None, model="m", build_image=False,
                      force=False, run=_Commands())


def test_the_service_runs_the_installed_command_with_the_setup_path(home, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setenv("PATH", "/home/u/.nvm/bin:/usr/bin")
    install.setup(ref="a", daemon_ref="a", server="https://ex.org", model="m",
                  build_image=False, force=False, run=_Commands())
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
    install.setup(ref="a", daemon_ref="a", server=None, model="m", build_image=False,
                  force=False, run=_Commands())
    with pytest.raises(SystemExit, match="--server"):
        service.install(start=False)


def test_the_gateway_serves_only_its_daemon(home):
    config = {"platform": str(home / "p"), "path": "/opt/node/bin:/usr/bin"}
    ctrl, gateway = runner_children(config, layout.platform_env(config), "s3cret")
    assert ctrl.argv[1:5] == ["-m", "uvicorn", "docker_ctrl.main:app", "--host"]  # no reload
    assert all(k.startswith("RUNNER_") or k == "PATH" for k in ctrl.env)
    assert gateway.env["GATEWAY_LOCAL_SECRET"] == "s3cret"
    assert gateway.env["GATEWAY_LOCAL_ONLY"] == "1"
    assert gateway.env["PATH"] == "/opt/node/bin:/usr/bin"


async def test_a_child_that_dies_is_restarted_and_all_are_stopped_at_the_end(tmp_path):
    flaky = Child(name="flaky", argv=[sys.executable, "-c", "print('up')"], cwd=tmp_path,
                  min_backoff=0.05, max_backoff=0.05, healthy_after_s=60)
    steady = Child(name="steady", argv=[sys.executable, "-c", "import time; time.sleep(60)"],
                   cwd=tmp_path)
    async with supervise([flaky, steady]):
        for _ in range(100):
            if flaky.starts >= 3 and steady.process is not None:
                break
            await asyncio.sleep(0.05)
        assert flaky.starts >= 3 and steady.starts == 1
    assert steady.process.returncode is not None        # stopped with the daemon


async def test_a_command_that_cannot_start_does_not_stop_the_others(tmp_path):
    missing = Child(name="missing", argv=[str(tmp_path / "nope")], cwd=tmp_path,
                    min_backoff=0.05, max_backoff=0.05)
    steady = Child(name="steady", argv=[sys.executable, "-c", "import time; time.sleep(60)"],
                   cwd=tmp_path)
    async with supervise([missing, steady]):
        for _ in range(40):
            if steady.process is not None:
                break
            await asyncio.sleep(0.05)
        assert steady.starts == 1 and missing.starts == 0
