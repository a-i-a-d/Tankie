"""Config tab: the human-drive recording settings (issue #196 TODO, #210).

``record_human_drive`` (bool), ``record_human_hz``, ``record_human_max_mb`` and
``record_human_min_free_mb`` sit in the Brain group. They take effect after a
brain restart. The drift guard (``tests/brain/test_ui_config_drift.py``) checks
their defaults and bounds against ``brain/config.py``.
"""

import base64
import math

import pytest
import yaml
from fastapi.testclient import TestClient

from brain.config import load_config as load_brain_config
from ui.app import create_app
from ui.config import UIConfig, load_config
from ui.settings import SettingsPaths, SettingsError, validate_values

DEFAULT_AUTH = {"Authorization": "Basic " + base64.b64encode(b"Tankie:Tankie").decode("ascii")}
JSON = {"Content-Type": "application/json", "Origin": "http://testserver"}


@pytest.fixture
def paths(tmp_path):
    return SettingsPaths(
        brain=str(tmp_path / "brain.yaml"),
        bridge=str(tmp_path / "serial_bridge.yaml"),
        ui=str(tmp_path / "ui.yaml"),
    )


def _client(paths):
    return TestClient(create_app(load_config(paths.ui), settings_paths=paths))


def _yaml(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# --- validation -----------------------------------------------------------------

def test_valid_recording_values_are_accepted():
    clean = validate_values("brain", {
        "record_human_drive": True,
        "record_human_hz": 5,
        "record_human_max_mb": 100,
        "record_human_min_free_mb": 0,
    })
    assert clean == {"record_human_drive": True, "record_human_hz": 5.0,
                     "record_human_max_mb": 100, "record_human_min_free_mb": 0}


@pytest.mark.parametrize("name, value", [
    ("record_human_drive", "yes"),          # a string is not a bool
    ("record_human_drive", 1),
    ("record_human_hz", 0),                 # brain: (0, 10]
    ("record_human_hz", 0.001),
    ("record_human_hz", 10.5),
    ("record_human_hz", "2"),               # JSON strings are never numbers
    ("record_human_hz", True),
    ("record_human_hz", math.nan),
    ("record_human_hz", math.inf),
    ("record_human_max_mb", 0),             # brain: >= 1
    ("record_human_max_mb", 1.5),
    ("record_human_max_mb", True),
    ("record_human_min_free_mb", -1),       # brain: >= 0
    ("record_human_min_free_mb", "200"),
])
def test_bad_recording_values_are_refused(name, value):
    with pytest.raises(SettingsError) as exc:
        validate_values("brain", {name: value})
    assert name in exc.value.errors


def test_unknown_recording_name_is_refused():
    with pytest.raises(SettingsError):
        validate_values("brain", {"record_human_speed": 1})


# --- the API --------------------------------------------------------------------

def test_get_shows_recording_off_by_default(paths):
    with _client(paths) as c:
        r = c.get("/api/config", headers=DEFAULT_AUTH)
    values = r.json()["groups"]["brain"]["values"]
    assert values["record_human_drive"] is False
    assert values["record_human_hz"] == 2.0
    assert values["record_human_max_mb"] == 500
    assert values["record_human_min_free_mb"] == 200


def test_save_recording_settings_writes_the_brain_file(paths):
    with _client(paths) as c:
        r = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON},
                   json={"record_human_drive": True, "record_human_hz": 0.5,
                         "record_human_max_mb": 64, "record_human_min_free_mb": 50})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["restart_required"] is True
    assert "restart tankie-brain" in body["message"]
    assert body["values"]["record_human_drive"] is True
    saved = _yaml(paths.brain)
    assert saved["record_human_drive"] is True
    assert saved["record_human_hz"] == 0.5
    assert saved["record_human_max_mb"] == 64
    assert saved["record_human_min_free_mb"] == 50


def test_brain_loader_reads_what_the_config_tab_wrote(paths):
    with _client(paths) as c:
        r = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON},
                   json={"record_human_drive": True, "record_human_hz": 0.5})
    assert r.status_code == 200, r.text
    cfg = load_brain_config(paths.brain, env={})
    assert cfg.record_human_drive is True
    assert cfg.record_human_hz == 0.5


def test_refused_recording_value_writes_nothing(paths):
    with _client(paths) as c:
        r = c.post("/api/config/brain", headers={**DEFAULT_AUTH, **JSON},
                   json={"record_human_drive": True, "record_human_hz": 99})
    assert r.status_code == 422
    assert "record_human_hz" in r.json()["errors"]
    import os
    assert not os.path.exists(paths.brain)     # the file is untouched
