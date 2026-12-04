"""Verified-credential cache, off-loop scrypt and the failure delay (issue #197).

Uses a stored scrypt hash (the default-password path does no scrypt, so it
cannot show the cache working). The middleware is also driven directly under
asyncio to check that the event loop stays responsive during a verification.
"""

import asyncio
import base64
import threading
import time

import pytest
from fastapi.testclient import TestClient

from ui import auth
from ui.app import create_app
from ui.config import load_config, write_auth

PASSWORD = "cache-test-pass-1"


def _auth(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    auth.clear_auth_cache()
    yield
    auth.clear_auth_cache()


@pytest.fixture
def hashed_config(tmp_path):
    path = tmp_path / "ui.yaml"
    write_auth(str(path), password=PASSWORD)
    return load_config(str(path))


@pytest.fixture
def scrypt_calls(monkeypatch):
    calls = []
    real = auth.verify_password

    def counting(password, stored):
        calls.append(password)
        return real(password, stored)

    monkeypatch.setattr(auth, "verify_password", counting)
    return calls


def test_correct_header_runs_scrypt_once(hashed_config, scrypt_calls):
    with TestClient(create_app(hashed_config)) as c:
        for _ in range(5):
            assert c.get("/", headers=_auth("Tankie", PASSWORD)).status_code == 200
    assert len(scrypt_calls) == 1


def test_wrong_password_is_never_cached(hashed_config, scrypt_calls, monkeypatch):
    monkeypatch.setattr(auth, "_FAILURE_DELAY_S", 0)
    with TestClient(create_app(hashed_config)) as c:
        for _ in range(3):
            assert c.get("/", headers=_auth("Tankie", "wrong-pass-xx")).status_code == 401
    assert len(scrypt_calls) == 3  # every failure re-checks
    assert len(auth._verified) == 0


def test_cache_is_bounded(hashed_config):
    for i in range(auth._AUTH_CACHE_MAX + 4):
        auth._remember(i.to_bytes(4, "big"))
    assert len(auth._verified) == auth._AUTH_CACHE_MAX
    # The oldest entries were evicted; the newest are kept.
    assert (0).to_bytes(4, "big") not in auth._verified
    assert (auth._AUTH_CACHE_MAX + 3).to_bytes(4, "big") in auth._verified


def test_write_auth_clears_cache(hashed_config, tmp_path, scrypt_calls):
    with TestClient(create_app(hashed_config)) as c:
        assert c.get("/", headers=_auth("Tankie", PASSWORD)).status_code == 200
    assert len(auth._verified) == 1
    write_auth(str(tmp_path / "ui.yaml"), password="another-pass-2")
    assert len(auth._verified) == 0


def test_changed_credentials_reject_old_header(hashed_config, tmp_path, scrypt_calls):
    """A new config (new hash) must not accept a header cached under the old one."""
    with TestClient(create_app(hashed_config)) as c:
        assert c.get("/", headers=_auth("Tankie", PASSWORD)).status_code == 200
    path = tmp_path / "rotated.yaml"
    write_auth(str(path), password="rotated-pass-9")
    with TestClient(create_app(load_config(str(path)))) as c:
        assert c.get("/", headers=_auth("Tankie", PASSWORD)).status_code == 401
        assert c.get("/", headers=_auth("Tankie", "rotated-pass-9")).status_code == 200


def test_auth_log_never_contains_the_password(hashed_config, caplog):
    caplog.set_level("DEBUG")
    with TestClient(create_app(hashed_config)) as c:
        assert c.get("/", headers=_auth("Tankie", "secret-guess-1")).status_code == 401
    assert "secret-guess-1" not in caplog.text
    assert "VGFua2ll" not in caplog.text  # the base64 of the attempt is not logged either


def test_scrypt_runs_off_the_loop_and_one_at_a_time(hashed_config, monkeypatch):
    """While a verification runs, the loop keeps ticking; only one runs at a time."""
    state = {"running": 0, "max_running": 0}
    lock = threading.Lock()

    def slow_check(config, username, password):
        with lock:
            state["running"] += 1
            state["max_running"] = max(state["max_running"], state["running"])
        time.sleep(0.3)  # blocking work, like scrypt
        with lock:
            state["running"] -= 1
        return True

    monkeypatch.setattr(auth, "check_credentials", slow_check)

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    middleware = auth.BasicAuthMiddleware(inner, hashed_config)

    async def one_request(password):
        scope = {"type": "http", "path": "/", "client": ("127.0.0.1", 1),
                 "headers": [(b"authorization", _auth("Tankie", password)["Authorization"].encode())]}
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        await middleware(scope, receive, send)
        return messages[0]["status"]

    async def ticker(stop: asyncio.Event):
        ticks = 0
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)
        return ticks

    async def run():
        stop = asyncio.Event()
        tick_task = asyncio.create_task(ticker(stop))
        statuses = await asyncio.gather(one_request("p-one-aaa"), one_request("p-two-bbb"),
                                        one_request("p-three-ccc"))
        stop.set()
        return statuses, await tick_task

    statuses, ticks = asyncio.run(run())
    assert statuses == [200, 200, 200]
    assert state["max_running"] == 1  # the semaphore serialises scrypt
    # 0.9 s of blocking work; a blocked loop would manage almost no ticks.
    assert ticks >= 30
