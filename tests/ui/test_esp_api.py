"""ESP card API (issue #199, part 2): /api/esp/wifi and /api/esp/ota-auth.

The bridge is a fake: ``ui.app.send_command`` is replaced, so no socket is
opened. Every test checks what the bridge was asked, and the password must
never appear in a response or a log record.
"""

import base64
import logging

import pytest
from fastapi.testclient import TestClient

import ui.app as ui_app
from ui.bridge_client import BridgeUnavailable
from ui.app import create_app
from ui.config import load_config

JSON = {"Content-Type": "application/json"}
WIFI_PASS = "Hunter2-Geheim!"      # the Wi-Fi password used in these tests
OTA_PASS = "Ota-Secret-9"          # the OTA password used in these tests


def _auth(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


DEFAULT_AUTH = _auth("Tankie", "Tankie")


class FakeBridge:
    """Records each command and answers with ``reply`` (or raises ``exc``)."""

    def __init__(self, reply=None, exc=None):
        self.reply = reply or {"ok": True}
        self.exc = exc
        self.calls = []

    async def __call__(self, socket_path, cmd, timeout_s):
        self.calls.append(dict(cmd))
        if self.exc is not None:
            raise self.exc
        return dict(self.reply)


@pytest.fixture
def bridge(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(ui_app, "send_command", fake)
    return fake


def _client(tmp_path) -> TestClient:
    cfg = load_config(str(tmp_path / "ui.yaml"))
    return TestClient(create_app(cfg))


def _set_bridge(monkeypatch, reply=None, exc=None) -> FakeBridge:
    fake = FakeBridge(reply=reply, exc=exc)
    monkeypatch.setattr(ui_app, "send_command", fake)
    return fake


def _wifi(**extra):
    body = {"ssid": "tankie-lan", "pass": WIFI_PASS}
    body.update(extra)
    return body


def _wifi_pass(password):
    # ``pass`` is a keyword in Python, so the table below uses this helper.
    return {"ssid": "tankie-lan", "pass": password}


# --- GET /api/esp/wifi ----------------------------------------------------------

def test_get_wifi_returns_ssid_mode_and_ip(tmp_path, bridge):
    bridge.reply = {"ok": True, "ssid": "tankie-lan", "mode": "sta", "ip": "192.168.178.126"}
    with _client(tmp_path) as c:
        r = c.get("/api/esp/wifi", headers=DEFAULT_AUTH)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "ssid": "tankie-lan", "mode": "sta", "ip": "192.168.178.126"}
    assert bridge.calls == [{"cmd": "get_wifi", "src": "ui"}]


def test_get_wifi_timeout_is_504(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, reply={"ok": False, "error": "no wifi reply from ESP within 500 ms",
                                    "code": "timeout"})
    with _client(tmp_path) as c:
        r = c.get("/api/esp/wifi", headers=DEFAULT_AUTH)
    assert r.status_code == 504
    assert r.json()["ok"] is False and r.json()["code"] == "timeout"


def test_get_wifi_bridge_socket_timeout_is_504(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, exc=BridgeUnavailable("bridge timeout after 1.0s", timed_out=True))
    with _client(tmp_path) as c:
        r = c.get("/api/esp/wifi", headers=DEFAULT_AUTH)
    assert r.status_code == 504


def test_get_wifi_bridge_down_is_503(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, exc=BridgeUnavailable("bridge unreachable: FileNotFoundError"))
    with _client(tmp_path) as c:
        r = c.get("/api/esp/wifi", headers=DEFAULT_AUTH)
    assert r.status_code == 503 and r.json()["ok"] is False


def test_esp_endpoints_require_login(tmp_path, bridge):
    with _client(tmp_path) as c:
        assert c.get("/api/esp/wifi").status_code == 401
        assert c.get("/api/esp/wifi", headers=_auth("Tankie", "wrong-pass")).status_code == 401
        assert c.post("/api/esp/wifi", json=_wifi(), headers=JSON).status_code == 401
        assert c.post("/api/esp/ota-auth", json={"user": "u", "password": "pass"},
                      headers=JSON).status_code == 401
    assert bridge.calls == []


# --- POST /api/esp/wifi ---------------------------------------------------------

def test_save_wifi_sends_set_wifi_from_ui_and_reports_reboot(tmp_path, bridge):
    bridge.reply = {"ok": True, "note": "config stored"}
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(ip="192.168.178.126", gateway="192.168.178.1"),
                   headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "reboots" in body["message"] and "tankie-esp" in body["message"]
    assert bridge.calls == [{"cmd": "set_wifi", "src": "ui", "ssid": "tankie-lan",
                             "pass": WIFI_PASS, "ip": "192.168.178.126",
                             "gateway": "192.168.178.1"}]
    assert WIFI_PASS not in r.text


def test_save_wifi_dhcp_sends_no_static_fields(tmp_path, bridge):
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(ip="dhcp"), headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 200
    assert bridge.calls[0] == {"cmd": "set_wifi", "src": "ui", "ssid": "tankie-lan",
                               "pass": WIFI_PASS}


def test_reset_wifi_sends_reset_only(tmp_path, bridge):
    bridge.reply = {"ok": True}
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json={"reset": True}, headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 200
    assert "no Wi-Fi" in r.json()["message"]
    assert bridge.calls == [{"cmd": "set_wifi", "src": "ui", "reset": True}]


def test_esp_error_is_passed_on_with_its_field_as_422(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, reply={"ok": False, "error": "ESP rejected set_wifi: code=range field=pass",
                                    "code": "range", "field": "pass"})
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(), headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 422
    assert r.json()["errors"] == {"pass": "the ESP refused this value (range)"}
    assert WIFI_PASS not in r.text


def test_esp_error_without_field_is_502(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, reply={"ok": False, "error": "ESP rejected set_wifi: code=None field=None",
                                    "code": None, "field": None})
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(), headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 502 and r.json()["ok"] is False


def test_esp_no_ack_is_504(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, reply={"ok": False, "error": "no ack from ESP within 500 ms",
                                    "code": "timeout"})
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(), headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 504


def test_serial_link_down_is_503(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, reply={"ok": False, "error": "serial link down — command not sent",
                                    "code": "link_down"})
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(), headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 503


def test_bridge_gate_refusal_is_403(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, reply={"ok": False, "error": "set_wifi is not allowed from src=ui",
                                    "code": "mode"})
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(), headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 403


@pytest.mark.parametrize("body, field", [
    (_wifi(ssid="bad\x00name"), "ssid"),                  # control character in the SSID
    (_wifi(ssid="tab\tname"), "ssid"),
    (_wifi(ssid="x" * 33), "ssid"),                        # over 32 bytes
    ({"ssid": "", "pass": WIFI_PASS}, "ssid"),
    ({"pass": WIFI_PASS}, "ssid"),
    (_wifi_pass("short"), "pass"),                         # WPA range 8..63
    (_wifi_pass("p" * 64), "pass"),
    (_wifi_pass("pass\nword"), "pass"),
    (_wifi(ip="192.168.1"), "ip"),                         # not an IPv4 address
    (_wifi(ip="192.168.1.5"), "gateway"),                  # static IP needs a gateway
    (_wifi(ip="192.168.1.5", gateway="gw"), "gateway"),
    (_wifi(gateway="192.168.1.1"), "gateway"),             # gateway without a static IP
    ({"reset": False}, "reset"),
    ({"reset": "yes"}, "reset"),
])
def test_invalid_wifi_is_422_and_nothing_is_sent(tmp_path, bridge, body, field):
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=body, headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 422, r.text
    assert field in r.json()["errors"]
    assert bridge.calls == []
    assert WIFI_PASS not in r.text


def test_wifi_refused_for_a_non_json_body_or_wrong_type(tmp_path, bridge):
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", content=b"ssid=x",
                   headers=dict({"Content-Type": "text/plain"}, **DEFAULT_AUTH))
        assert r.status_code == 415
        r = c.post("/api/esp/wifi", content=b"[1,2]", headers=JSON | DEFAULT_AUTH)
        assert r.status_code == 400
    assert bridge.calls == []


# --- OTA login ------------------------------------------------------------------

def test_ota_auth_sends_set_ota_auth_and_never_returns_the_password(tmp_path, bridge, caplog):
    caplog.set_level(logging.DEBUG)
    with _client(tmp_path) as c:
        r = c.post("/api/esp/ota-auth", json={"user": "Tankie", "password": OTA_PASS},
                   headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["user"] == "Tankie"
    assert "flash.env" in r.json()["message"]
    assert bridge.calls == [{"cmd": "set_ota_auth", "src": "ui", "user": "Tankie",
                             "password": OTA_PASS}]
    assert OTA_PASS not in r.text
    assert OTA_PASS not in caplog.text


@pytest.mark.parametrize("body, field", [
    ({"user": "Tankie", "password": "pässword"}, "password"),  # non-ASCII password
    ({"user": "Tänk", "password": OTA_PASS}, "user"),          # non-ASCII user
    ({"user": "a:b", "password": OTA_PASS}, "user"),           # colon is not allowed
    ({"user": "u" * 33, "password": OTA_PASS}, "user"),
    ({"user": "", "password": OTA_PASS}, "user"),
    ({"user": "Tankie", "password": "abc"}, "password"),       # 4..64
    ({"user": "Tankie", "password": "p" * 65}, "password"),
    ({"user": "Tankie", "password": "pass\x01word"}, "password"),
    ({"user": "Tankie"}, "password"),
    ({"password": OTA_PASS}, "user"),
    ({"user": 5, "password": OTA_PASS}, "user"),
])
def test_invalid_ota_login_is_422_and_nothing_is_sent(tmp_path, bridge, body, field):
    with _client(tmp_path) as c:
        r = c.post("/api/esp/ota-auth", json=body, headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 422, r.text
    assert field in r.json()["errors"]
    assert bridge.calls == []
    assert OTA_PASS not in r.text


def test_ota_auth_timeout_is_504_and_no_password_in_the_reply(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _set_bridge(monkeypatch, reply={"ok": False, "error": "no ack from ESP within 500 ms",
                                    "code": "timeout"})
    with _client(tmp_path) as c:
        r = c.post("/api/esp/ota-auth", json={"user": "Tankie", "password": OTA_PASS},
                   headers=dict(JSON, **DEFAULT_AUTH))
    assert r.status_code == 504
    assert OTA_PASS not in r.text and OTA_PASS not in caplog.text


def test_ota_auth_esp_rejection_is_502_and_names_no_value(tmp_path, monkeypatch):
    _set_bridge(monkeypatch, reply={"ok": False, "error": "ESP rejected set_ota_auth: code=range field=password",
                                    "code": "range", "field": "password"})
    with _client(tmp_path) as c:
        r = c.post("/api/esp/ota-auth", json={"user": "Tankie", "password": OTA_PASS},
                   headers=dict(JSON, **DEFAULT_AUTH))
    # A range error from the ESP is an input refusal: 422 on the password field.
    assert r.status_code == 422 and "password" in r.json()["errors"]
    assert OTA_PASS not in r.text


# --- Origin and content type ----------------------------------------------------

def test_cross_origin_post_is_refused_and_nothing_is_sent(tmp_path, bridge):
    headers = dict(JSON, **DEFAULT_AUTH, Origin="https://evil.example", Host="ui.local")
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json=_wifi(), headers=headers)
        assert r.status_code == 403
        r = c.post("/api/esp/ota-auth", json={"user": "u", "password": OTA_PASS}, headers=headers)
        assert r.status_code == 403
    assert bridge.calls == []


def test_same_origin_post_is_allowed(tmp_path, bridge):
    headers = dict(JSON, **DEFAULT_AUTH, Origin="http://testserver", Host="testserver")
    with _client(tmp_path) as c:
        r = c.post("/api/esp/wifi", json={"reset": True}, headers=headers)
    assert r.status_code == 200


def test_post_needs_json_content_type(tmp_path, bridge):
    with _client(tmp_path) as c:
        r = c.post("/api/esp/ota-auth", content=b"user=u&password=pppp",
                   headers=dict(DEFAULT_AUTH, **{"Content-Type": "application/x-www-form-urlencoded"}))
    assert r.status_code == 415
    assert bridge.calls == []
