"""HTTP and WebSocket behaviour of the Pi UI app (issue #197).

The bridge is a fake Unix-socket server in a thread (no hardware, no Pi).
"""

import base64
import json
import os
import re
import shutil
import socketserver
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ui.app import create_app
from ui.config import UIConfig, write_auth
from ui.config import load_config

DEFAULT_AUTH = {"Authorization": "Basic " + base64.b64encode(b"Tankie:Tankie").decode("ascii")}


def _auth(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


class FakeBridge:
    """A one-line-in, one-line-out Unix socket server like bridge.py's socket loop."""

    def __init__(self, reply: bytes | None):
        self.reply = reply  # None = never answer (timeout test)
        self.requests: list[bytes] = []
        self._dir = tempfile.mkdtemp(prefix="tui", dir="/tmp")  # short path: AF_UNIX limit
        self.path = os.path.join(self._dir, "bridge.sock")
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(65536)
                outer.requests.append(line)
                if outer.reply is None:
                    threading.Event().wait(5)  # hold the connection open
                    return
                self.wfile.write(outer.reply)

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self._server = Server(self.path, Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        shutil.rmtree(self._dir, ignore_errors=True)


@pytest.fixture
def bridge():
    fake = FakeBridge(reply=b'{"link_up": true, "battery": 7.42, "speed": 0}\n')
    yield fake
    fake.close()


def _client(bridge_socket: str = "/nonexistent/bridge.sock", timeout: float = 1.0, **kw) -> TestClient:
    cfg = UIConfig(bridge_socket=bridge_socket, bridge_timeout_s=timeout, **kw)
    return TestClient(create_app(cfg))


# --- login -----------------------------------------------------------------

def test_no_credentials_is_401_with_realm():
    with _client() as c:
        r = c.get("/")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Basic realm="Tankie"'
    assert r.json() == {"ok": False, "error": "unauthorized"}


def test_wrong_password_and_wrong_user_are_401():
    with _client() as c:
        assert c.get("/", headers=_auth("Tankie", "nope")).status_code == 401
        assert c.get("/", headers=_auth("admin", "Tankie")).status_code == 401


def test_malformed_authorization_header_is_401():
    with _client() as c:
        assert c.get("/", headers={"Authorization": "Bearer abc"}).status_code == 401
        assert c.get("/", headers={"Authorization": "Basic !!!notbase64"}).status_code == 401
        no_colon = base64.b64encode(b"TankieTankie").decode("ascii")
        assert c.get("/", headers={"Authorization": f"Basic {no_colon}"}).status_code == 401


def test_defaults_log_in():
    with _client() as c:
        r = c.get("/", headers=DEFAULT_AUTH)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_stored_password_replaces_default(tmp_path):
    path = tmp_path / "ui.yaml"
    write_auth(str(path), password="fresh-pass-1")
    app = create_app(load_config(str(path)))
    with TestClient(app) as c:
        assert c.get("/", headers=_auth("Tankie", "Tankie")).status_code == 401
        assert c.get("/", headers=_auth("Tankie", "fresh-pass-1")).status_code == 200


def test_static_files_are_protected():
    with _client() as c:
        assert c.get("/static/app.js").status_code == 401
        assert c.get("/static/style.css").status_code == 401
        r = c.get("/static/app.js", headers=DEFAULT_AUTH)
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"] or "text" in r.headers["content-type"]


def test_api_is_protected():
    with _client() as c:
        assert c.get("/api/state").status_code == 401


def test_unknown_route_is_401_without_credentials_not_404():
    # Auth runs before routing, so an anonymous caller learns nothing about routes.
    with _client() as c:
        assert c.get("/does-not-exist").status_code == 401


def test_docs_are_disabled():
    with _client() as c:
        assert c.get("/docs", headers=DEFAULT_AUTH).status_code == 404
        assert c.get("/openapi.json", headers=DEFAULT_AUTH).status_code == 404


# --- page ------------------------------------------------------------------

def test_page_has_viewport_and_two_tabs():
    with _client() as c:
        html = c.get("/", headers=DEFAULT_AUTH).text
    assert 'name="viewport"' in html
    assert "Control" in html and "Config" in html
    assert 'id="panel-control"' in html and 'id="panel-config"' in html
    assert "/static/app.js" in html and "/static/style.css" in html


def test_control_tab_has_camera_joystick_not_sliders():
    # Issue #228: pan/tilt are a joystick beside the video, not range sliders.
    with _client() as c:
        html = c.get("/", headers=DEFAULT_AUTH).text
        js = c.get("/static/app.js", headers=DEFAULT_AUTH).text
    assert 'type="range"' not in html
    assert 'id="camera-stick"' in html and 'id="camera-knob"' in html
    assert 'id="drive-stick"' in html and 'id="drive-knob"' in html
    assert 'id="center"' in html
    # Every element app.js looks up by id must exist in the page.
    looked_up = set(re.findall(r'\$\("([^"]+)"\)', js)) | set(re.findall(r'getElementById\("([^"]+)"\)', js))
    assert looked_up
    for element_id in sorted(looked_up):
        assert 'id="%s"' % element_id in html, element_id


# --- WebSocket -------------------------------------------------------------

def test_ws_ping_rejected_without_credentials():
    with _client() as c:
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect("/ws/ping"):
                pass
    assert exc.value.code == 1008


def test_ws_ping_rejected_with_wrong_credentials():
    with _client() as c:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/ping", headers=_auth("Tankie", "bad")):
                pass


def test_ws_ping_accepted_with_credentials():
    with _client() as c:
        with c.websocket_connect("/ws/ping", headers=DEFAULT_AUTH) as ws:
            assert ws.receive_text() == "pong"


# --- /api/state ------------------------------------------------------------

def test_api_state_returns_bridge_state(bridge):
    with _client(bridge.path) as c:
        r = c.get("/api/state", headers=DEFAULT_AUTH)
    assert r.status_code == 200
    assert r.json() == {"link_up": True, "battery": 7.42, "speed": 0}
    # The request the bridge received: one JSON line with src=ui.
    assert json.loads(bridge.requests[-1]) == {"cmd": "state", "src": "ui"}


def test_api_state_503_when_bridge_missing():
    with _client("/nonexistent/bridge.sock") as c:
        r = c.get("/api/state", headers=DEFAULT_AUTH)
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False
    assert "unreachable" in body["error"]


def test_api_state_503_on_timeout():
    slow = FakeBridge(reply=None)
    try:
        with _client(slow.path, timeout=0.2) as c:
            r = c.get("/api/state", headers=DEFAULT_AUTH)
        assert r.status_code == 503
        assert "timeout" in r.json()["error"]
    finally:
        slow.close()


def test_api_state_503_on_malformed_reply():
    bad = FakeBridge(reply=b"not json\n")
    try:
        with _client(bad.path) as c:
            r = c.get("/api/state", headers=DEFAULT_AUTH)
        assert r.status_code == 503
        assert r.json()["ok"] is False
    finally:
        bad.close()
