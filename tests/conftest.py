import pytest


@pytest.fixture(autouse=True)
def _private_config(tmp_path, monkeypatch):
    """The installation id and the credentials of a test live in its tmp_path."""
    monkeypatch.setenv("EXANUM_DAEMON_CREDENTIALS", str(tmp_path / "cfg" / "credentials.json"))
