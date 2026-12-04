"""Config tab API (issue #199): GET/POST /api/config, validation, atomic writes, login change.

The three files the tab edits live in a temp dir, so nothing touches /etc.
"""

import base64
import os

import pytest
import yaml
from fastapi.testclient import TestClient

from ui.app import create_app
from ui.config import UIConfig, load_config, write_auth
from ui.settings import SettingsPaths

JSON = {"Content-Type": "application/json"}


def _auth(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


DEFAULT_AUTH = _auth("Tankie", "Tankie")


@pytest.fixture
def paths(tmp_path):
    return SettingsPaths(
        brain=str(tmp_path / "brain.yaml"),
        bridge=str(tmp_path / "serial_bridge.yaml"),
        ui=str(tmp_path / "ui.yaml"),
    )


def _client(paths: SettingsPaths, cfg: UIConfig | None = None) -> TestClient:
    cfg = cfg or load_config(paths.ui)
    return TestClient(create_app(cfg, settings_paths=paths))


def _yaml(path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# --- GET ------------------------------------------------------------------------

def test_get_returns_current_values_with_defaults_when_files_are_missing(paths):
    with _client(paths) as c:
        r = c.get("/api/config", headers=DEFAULT_AUTH)
    assert r.status_code == 200
    groups = r.json()["groups"]
    assert groups["brain"]["values"]["vlm_model"] == "ornith-1.5-9b-obliterated-q4"
    assert groups["brain"]["values"]["timeouts.vlm_chat_s"] == 60.0
    assert groups["bridge"]["values"]["control_start.drive"] == "human"
    assert groups["bridge"]["values"]["command_timeout_ms_human"] == 500
    assert groups["ui"]["values"] == {
        "on_driver_disconnect": "stay_human",
        "username": "Tankie",
        "password_is_default": True,
    }


def test_get_never_returns_the_password_hash(paths):
    write_auth(paths.ui, password="correct-horse-1")
    with _client(paths) as c:
        r = c.get("/api/config", headers=_auth("Tankie", "correct-horse-1"))
    assert r.status_code == 200
    assert "scrypt" not in r.text
    assert "password_hash" not in r.text
    assert r.json()["groups"]["ui"]["values"]["password_is_default"] is False


def test_get_reports_an_unreadable_file_per_group(paths):
    with open(paths.brain, "w", encoding="utf-8") as fh:
        fh.write("reflex_hz: [unclosed\n")
    with _client(paths) as c:
        r = c.get("/api/config", headers=DEFAULT_AUTH)
    assert r.status_code == 200
    brain = r.json()["groups"]["brain"]
    assert brain["values"] is None
    assert "not valid YAML" in brain["error"]
    assert r.json()["groups"]["bridge"]["values"] is not None


# --- auth on every config endpoint ----------------------------------------------

def test_config_endpoints_require_login(paths):
    body = {"reflex_hz": 5}
    with _client(paths) as c:
        assert c.get("/api/config").status_code == 401
        assert c.post("/api/config/brain", json=body).status_code == 401
        assert c.post("/api/config/bridge", json=body).status_code == 401
        assert c.post("/api/config/ui", json=body).status_code == 401
        assert c.post("/api/config/brain", json=body,
                      headers=_auth("Tankie", "wrong-pass")).status_code == 401
    assert not os.path.exists(paths.brain)  # nothing was written


# --- POST brain / bridge -----------------------------------------------------------

def test_brain_save_writes_only_the_edited_keys_and_asks_for_a_restart(paths):
    with open(paths.brain, "w", encoding="utf-8") as fh:
        yaml.safe_dump({
            "localai_base_url": "http://192.168.1.5:8080/v1",
            "timeouts": {"chat_s": 5.0, "vlm_chat_s": 60.0, "speak_s": 9.0},
            "reflex_hz": 10,
        }, fh)
    with _client(paths) as c:
        r = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON},
                   json={"reflex_hz": 20, "timeouts.vlm_chat_s": 90, "human_mode_task": "pause"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["restart_required"] is True
    assert "restart tankie-brain" in body["message"]
    assert body["values"]["reflex_hz"] == 20
    assert body["values"]["timeouts.vlm_chat_s"] == 90.0
    saved = _yaml(paths.brain)
    assert saved["reflex_hz"] == 20
    assert saved["human_mode_task"] == "pause"
    assert saved["timeouts"] == {"chat_s": 5.0, "vlm_chat_s": 90.0, "speak_s": 9.0}
    assert saved["localai_base_url"] == "http://192.168.1.5:8080/v1"  # not in the form, kept


def test_brain_save_creates_a_missing_file_with_mode_0644(paths):
    with _client(paths) as c:
        r = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON}, json={"deliberate_hz": 3})
    assert r.status_code == 200
    assert _yaml(paths.brain) == {"deliberate_hz": 3}
    assert oct(os.stat(paths.brain).st_mode & 0o777) == "0o644"


def test_bridge_save_keeps_the_mode_and_unrelated_keys(paths):
    with open(paths.bridge, "w", encoding="utf-8") as fh:
        yaml.safe_dump({"serial_port": "/dev/ttyS0", "baud": 921600,
                        "human_profile": {"enabled": False, "max_speed": 255, "max_steer": 255}}, fh)
    os.chmod(paths.bridge, 0o640)
    with _client(paths) as c:
        r = c.post("/api/config/bridge", headers={**DEFAULT_AUTH, **JSON},
                   json={"human_profile.enabled": True, "human_profile.max_speed": 80,
                         "control_start.drive": "ai", "maintenance_start": True})
    assert r.status_code == 200, r.text
    assert "restart tankie-serial" in r.json()["message"]
    saved = _yaml(paths.bridge)
    assert saved["serial_port"] == "/dev/ttyS0" and saved["baud"] == 921600
    assert saved["human_profile"] == {"enabled": True, "max_speed": 80, "max_steer": 255}
    assert saved["control_start"] == {"drive": "ai"}
    assert saved["maintenance_start"] is True
    assert oct(os.stat(paths.bridge).st_mode & 0o777) == "0o640"
    assert [p for p in os.listdir(os.path.dirname(paths.bridge)) if p.startswith(".")] == []


def test_failed_validation_writes_nothing(paths):
    with open(paths.brain, "w", encoding="utf-8") as fh:
        fh.write("reflex_hz: 10\n")
    before = open(paths.brain, encoding="utf-8").read()
    with _client(paths) as c:
        r = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON},
                   json={"reflex_hz": 500, "human_mode_task": "explode", "vlm_model": "bad name!"})
    assert r.status_code == 422
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "invalid settings"
    assert set(body["errors"]) == {"reflex_hz", "human_mode_task", "vlm_model"}
    assert body["errors"]["reflex_hz"] == "must be a whole number from 1 to 50"
    assert "cancel" in body["errors"]["human_mode_task"]
    assert open(paths.brain, encoding="utf-8").read() == before


@pytest.mark.parametrize("group,values", [
    ("brain", {"reflex_hz": 0}),
    ("brain", {"reflex_hz": 10.5}),          # whole numbers only
    ("brain", {"reflex_hz": "10"}),          # no strings for numbers
    ("brain", {"reflex_hz": True}),          # bool is not an int
    ("brain", {"timeouts.chat_s": 1e9}),
    ("brain", {"vlm_model": ""}),
    ("brain", {"vlm_model": "x" * 129}),
    ("brain", {"vlm_model": "a;rm -rf /"}),
    ("brain", {"localai_base_url": "http://evil"}),  # not an editable key
    ("bridge", {"control_start.drive": "driver"}),
    ("bridge", {"auto_profile.max_speed": 256}),
    ("bridge", {"auto_profile.enabled": "yes"}),
    ("bridge", {"command_timeout_ms_human": 10}),
    ("ui", {"on_driver_disconnect": "reboot"}),
])
def test_bad_values_are_422(paths, group, values):
    with _client(paths) as c:
        r = c.post(f"/api/config/{group}", headers={**DEFAULT_AUTH, **JSON}, json=values)
    assert r.status_code == 422
    assert r.json()["errors"]


def test_non_finite_numbers_are_422(paths):
    # JSON NaN/Infinity are not valid JSON; Python's parser accepts them, so the
    # schema has to refuse them too.
    with _client(paths) as c:
        r = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON},
                   content=b'{"timeouts.chat_s": NaN}')
    assert r.status_code == 422


def test_unknown_group_is_404(paths):
    with _client(paths) as c:
        r = c.post("/api/config/serial", headers={**DEFAULT_AUTH, **JSON}, json={})
    assert r.status_code == 404


def test_body_must_be_json_object_and_small(paths):
    with _client(paths) as c:
        form = c.post("/api/config/brain", headers=DEFAULT_AUTH, data={"reflex_hz": "5"})
        assert form.status_code == 415
        not_json = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON}, content=b"{nope")
        assert not_json.status_code == 400
        as_list = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON}, content=b"[1, 2]")
        assert as_list.status_code == 400
        huge = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON},
                      content=b'{"vlm_model": "' + b"a" * 9000 + b'"}')
        assert huge.status_code == 413
    assert not os.path.exists(paths.brain)


def test_cross_origin_save_is_refused(paths):
    with _client(paths) as c:
        r = c.post("/api/config/brain", json={"reflex_hz": 5},
                   headers={**DEFAULT_AUTH, **JSON, "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert not os.path.exists(paths.brain)


def test_save_over_an_unusable_file_is_refused_not_overwritten(paths):
    with open(paths.bridge, "w", encoding="utf-8") as fh:
        fh.write("control_start: [unclosed\n")
    before = open(paths.bridge, encoding="utf-8").read()
    with _client(paths) as c:
        r = c.post("/api/config/bridge", headers={**DEFAULT_AUTH, **JSON}, json={"maintenance_start": True})
    assert r.status_code == 409
    assert open(paths.bridge, encoding="utf-8").read() == before


def test_no_temp_files_are_left_behind(paths):
    with _client(paths) as c:
        c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON}, json={"reflex_hz": 5})
        c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON}, json={"reflex_hz": 500})
    leftovers = [p for p in os.listdir(os.path.dirname(paths.brain)) if p.startswith(".")]
    assert leftovers == []


# --- POST ui: on_driver_disconnect (live) and login ------------------------------

def test_on_driver_disconnect_is_saved_and_applies_at_once(paths):
    with _client(paths) as c:
        r = c.post("/api/config/ui", headers={**DEFAULT_AUTH, **JSON},
                   json={"on_driver_disconnect": "switch_to_ai"})
        assert r.status_code == 200, r.text
        assert r.json()["restart_required"] is False
        assert r.json()["message"] == "saved; applied now."
        again = c.get("/api/config", headers=DEFAULT_AUTH).json()
    assert again["groups"]["ui"]["values"]["on_driver_disconnect"] == "switch_to_ai"
    assert _yaml(paths.ui)["on_driver_disconnect"] == "switch_to_ai"


def test_password_change_needs_the_current_password(paths):
    write_auth(paths.ui, password="old-password-1")
    before = open(paths.ui, encoding="utf-8").read()
    with _client(paths) as c:
        missing = c.post("/api/config/ui", headers={**_auth("Tankie", "old-password-1"), **JSON},
                         json={"new_password": "new-password-2"})
        assert missing.status_code == 422
        assert "current_password" in missing.json()["errors"]

        wrong = c.post("/api/config/ui", headers=_auth("Tankie", "old-password-1"), json={
            "current_password": "not-the-password", "new_password": "new-password-2"})
        assert wrong.status_code == 403
        assert wrong.json()["errors"] == {"current_password": "wrong password"}

        short = c.post("/api/config/ui", headers=_auth("Tankie", "old-password-1"), json={
            "current_password": "old-password-1", "new_password": "short"})
        assert short.status_code == 422
        assert "new_password" in short.json()["errors"]
    assert open(paths.ui, encoding="utf-8").read() == before


def test_password_change_takes_effect_without_a_restart(paths):
    write_auth(paths.ui, password="old-password-1")
    with _client(paths) as c:
        assert c.get("/api/config", headers=_auth("Tankie", "old-password-1")).status_code == 200
        r = c.post("/api/config/ui", headers=_auth("Tankie", "old-password-1"), json={
            "current_password": "old-password-1",
            "new_password": "new-password-2",
            "username": "driver",
        })
        assert r.status_code == 200, r.text
        assert "Log in again" in r.json()["message"]
        assert c.get("/api/config", headers=_auth("Tankie", "old-password-1")).status_code == 401
        assert c.get("/api/config", headers=_auth("Tankie", "new-password-2")).status_code == 401
        assert c.get("/api/config", headers=_auth("driver", "new-password-2")).status_code == 200
    saved = load_config(paths.ui)
    assert saved.username == "driver"
    assert "old-password-1" not in open(paths.ui, encoding="utf-8").read()


def test_password_change_keeps_on_driver_disconnect_and_other_keys(paths):
    write_auth(paths.ui, password="old-password-1")
    with open(paths.ui, "a", encoding="utf-8") as fh:
        fh.write("bridge_timeout_s: 2.5\n")
    with _client(paths) as c:
        r = c.post("/api/config/ui", headers=_auth("Tankie", "old-password-1"), json={
            "current_password": "old-password-1",
            "new_password": "new-password-2",
            "on_driver_disconnect": "switch_to_ai",
        })
    assert r.status_code == 200, r.text
    saved = _yaml(paths.ui)
    assert saved["on_driver_disconnect"] == "switch_to_ai"
    assert saved["bridge_timeout_s"] == 2.5
    assert saved["auth"]["password_hash"].startswith("scrypt$")


def test_mismatched_login_fields_are_rejected_by_the_server_too(paths):
    write_auth(paths.ui, password="old-password-1")
    with _client(paths) as c:
        r = c.post("/api/config/ui", headers=_auth("Tankie", "old-password-1"), json={
            "current_password": "old-password-1", "new_password": "new-password-2",
            "username": "bad:name"})
    assert r.status_code == 422
    assert "username" in r.json()["errors"]


def test_login_change_closes_open_control_sockets(paths):
    from starlette.websockets import WebSocketDisconnect

    write_auth(paths.ui, password="old-password-1")
    with _client(paths) as c:
        with c.websocket_connect("/ws/control", headers=_auth("Tankie", "old-password-1")) as ws:
            ws.receive_json()  # the first state push: the socket is up
            r = c.post("/api/config/ui", headers=_auth("Tankie", "old-password-1"), json={
                "current_password": "old-password-1", "new_password": "new-password-2"})
            assert r.status_code == 200, r.text
            with pytest.raises(WebSocketDisconnect) as closed:
                for _ in range(50):  # drain anything queued before the close
                    ws.receive_json()
            assert closed.value.code == 1008
        # A socket opened after the change needs the new login.
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/control", headers=_auth("Tankie", "old-password-1")):
                pass
        with c.websocket_connect("/ws/control", headers=_auth("Tankie", "new-password-2")) as ws2:
            assert ws2.receive_json()["type"] in ("state", "error")


def test_saves_that_do_not_change_the_login_keep_control_sockets(paths):
    with _client(paths) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.receive_json()
            r = c.post("/api/config/ui", headers=DEFAULT_AUTH, json={"on_driver_disconnect": "switch_to_ai"})
            assert r.status_code == 200
            assert ws.receive_json()["type"] in ("state", "error")
