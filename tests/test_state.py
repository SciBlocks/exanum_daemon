import json

import pytest

from exanum_daemon import state


def test_the_state_round_trips_where_the_env_says(tmp_path, monkeypatch):
    monkeypatch.setenv(state.STATE_ENV, str(tmp_path / "d" / "daemon.json"))
    state.write({"owner": "alice", "secrets_root": "/x"})
    assert state.read() == {"owner": "alice", "secrets_root": "/x"}
    assert json.loads((tmp_path / "d" / "daemon.json").read_text())["owner"] == "alice"


def test_xdg_state_home_is_honoured(tmp_path, monkeypatch):
    monkeypatch.delenv(state.STATE_ENV, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert state.path() == tmp_path / "exanum-daemon" / "daemon.json"


def test_no_state_says_to_start_the_daemon_first(tmp_path, monkeypatch):
    monkeypatch.setenv(state.STATE_ENV, str(tmp_path / "missing.json"))
    with pytest.raises(SystemExit, match="start the daemon once"):
        state.read()
