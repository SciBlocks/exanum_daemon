"""The device flow and the stored sign-in, against a scripted Keycloak."""

import base64
import json
import stat

import httpx
import pytest

from exanum_daemon import signin

SERVER = "http://exanum.test"
ISSUER = "http://kc.test/realms/r"


def _jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{body}.s"


class FakeKeycloak:
    def __init__(self, pending: int = 2, mode: str = "keycloak"):
        self.pending, self.mode = pending, mode
        self.refreshes = 0
        self.refresh_ok = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url, form = str(request.url), dict(httpx.QueryParams(request.content.decode()))
        if url == SERVER + "/auth/config":
            return httpx.Response(200, json={"mode": self.mode, "issuer": ISSUER,
                                             "client_id": "spa",
                                             "daemon_client_id": "exanum-daemon"})
        if url.endswith("/auth/device"):
            assert form["scope"] == "openid offline_access"
            return httpx.Response(200, json={
                "device_code": "dc", "user_code": "ABCD-EFGH", "interval": 1,
                "verification_uri": ISSUER + "/device",
                "verification_uri_complete": ISSUER + "/device?user_code=ABCD-EFGH"})
        if url.endswith("/token") and form["grant_type"].endswith("device_code"):
            if self.pending:
                self.pending -= 1
                return httpx.Response(400, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": _jwt({"preferred_username": "alice"}),
                                             "refresh_token": "rt-1"})
        if url.endswith("/token") and form["grant_type"] == "refresh_token":
            if not self.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.refreshes += 1
            return httpx.Response(200, json={"access_token": f"at-{self.refreshes}",
                                             "refresh_token": f"rt-{self.refreshes + 1}"})
        return httpx.Response(404)


@pytest.fixture(autouse=True)
def creds(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "credentials.json"
    monkeypatch.setenv(signin.CREDENTIALS_ENV, str(path))
    return path


async def _no_sleep(_):
    pass


async def test_device_login_waits_for_approval_then_keeps_only_the_refresh_token(creds):
    kc, said = FakeKeycloak(pending=2), []
    async with httpx.AsyncClient(transport=httpx.MockTransport(kc)) as client:
        await signin.device_login(SERVER, client, say=said.append, sleep=_no_sleep)
    assert "ABCD-EFGH" in said[0] and "user_code=ABCD-EFGH" in said[0]
    assert said[-1] == "Signed in as alice."
    assert json.loads(creds.read_text()) == {SERVER: {
        "issuer": ISSUER, "client_id": "exanum-daemon", "refresh_token": "rt-1"}}
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600


async def test_each_connection_gets_a_fresh_access_token_and_keeps_the_rotation(creds):
    kc = FakeKeycloak(pending=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(kc)) as client:
        await signin.device_login(SERVER, client, say=lambda _: None, sleep=_no_sleep)
        assert await signin.access_token(SERVER, client) == "at-1"
        assert await signin.access_token(SERVER + "/", client) == "at-2"
    assert signin.stored(SERVER)["refresh_token"] == "rt-3"
    assert "at-" not in creds.read_text(), "an access token was written down"


async def test_a_revoked_sign_in_says_to_log_in_again(creds):
    kc = FakeKeycloak(pending=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(kc)) as client:
        await signin.device_login(SERVER, client, say=lambda _: None, sleep=_no_sleep)
        kc.refresh_ok = False
        with pytest.raises(signin.SignInRequired, match="exanum-daemon login"):
            await signin.access_token(SERVER, client)


async def test_no_sign_in_means_none_and_a_mock_server_needs_none():
    kc = FakeKeycloak(mode="mock")
    async with httpx.AsyncClient(transport=httpx.MockTransport(kc)) as client:
        assert await signin.access_token(SERVER, client) is None
        with pytest.raises(signin.SignInRequired, match="does not use Keycloak"):
            await signin.device_login(SERVER, client, say=lambda _: None, sleep=_no_sleep)


def test_logout_forgets_one_server():
    signin._save_all({SERVER: {"refresh_token": "x"}, "http://other": {"refresh_token": "y"}})
    assert signin.forget(SERVER + "/") is True
    assert signin.forget(SERVER) is False
    assert signin.stored("http://other") == {"refresh_token": "y"}


async def test_concurrent_callers_share_one_exchange(creds):
    """With rotation a refresh token works once: two exchanges would spend it twice."""
    import asyncio
    kc = FakeKeycloak(pending=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(kc)) as client:
        await signin.device_login(SERVER, client, say=lambda _: None, sleep=_no_sleep)
        first, second = await asyncio.gather(signin.access_token(SERVER, client),
                                             signin.access_token(SERVER, client))
    assert first == second == "at-1" and kc.refreshes == 1
    assert signin.stored(SERVER)["refresh_token"] == "rt-2"


async def test_a_cancelled_caller_does_not_lose_the_rotated_token(creds):
    import asyncio
    kc = FakeKeycloak(pending=0)
    released = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        if "refresh_token" in request.content.decode():
            await released.wait()               # Keycloak answers after the caller left
        return kc(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        await signin.device_login(SERVER, client, say=lambda _: None, sleep=_no_sleep)
        caller = asyncio.create_task(signin.access_token(SERVER, client))
        await asyncio.sleep(0.05)
        caller.cancel()
        released.set()
        await signin._in_flight[signin._key(SERVER)]
    assert signin.stored(SERVER)["refresh_token"] == "rt-2", "the rotated token was lost"


async def test_revoke_ends_the_sign_in_at_keycloak(creds):
    seen = []
    kc = FakeKeycloak(pending=0)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/revoke"):
            seen.append(dict(httpx.QueryParams(request.content.decode())))
            return httpx.Response(200)
        return kc(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await signin.device_login(SERVER, client, say=lambda _: None, sleep=_no_sleep)
        assert await signin.revoke(SERVER, client) is True
        assert await signin.revoke("http://never-signed-in", client) is False
    assert seen == [{"client_id": "exanum-daemon", "token": "rt-1",
                     "token_type_hint": "refresh_token"}]
