"""The control tab shows the brain's live state (issue #210).

The UI reads the brain's ``brain_state_file`` (written by ``brain/live_state.py``)
through a 0.5 s cache. These tests cover the reader (missing, old, malformed,
unsupported and valid files; the cache; logging), the control hub's state push,
the websocket push, and the ``brain_state_file`` config key.

No brain process runs here: the files are written by the test. The bridge is
unreachable (a missing socket), which the push reports as an error, not a crash.
"""

import asyncio
import base64
import json
import logging
import os
import time

import pytest
from fastapi.testclient import TestClient

from ui.app import create_app
from ui.brain_state import BRAIN_CACHE_S, BrainStateReader, unconfigured
from ui.config import DEFAULT_BRAIN_STATE_FILE, ConfigError, UIConfig, load_config
from ui.control import ControlHub, ControlTiming

DEFAULT_AUTH = {"Authorization": "Basic " + base64.b64encode(b"Tankie:Tankie").decode("ascii")}
FAST = ControlTiming(tick_s=0.05, keepalive_s=0.2, heartbeat_timeout_s=1.0, state_poll_s=0.5)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _write_live(path, *, written_at, task="drive to the box", version=1, **extra):
    data = {"version": version, "written_at": written_at, "task": task,
            "pending_action": None, "last_vlm": None, "health": {"reflex_running": True}}
    data.update(extra)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def _reader(path, clock, wall=None, cache_s=BRAIN_CACHE_S):
    return BrainStateReader(str(path), clock=clock, wall=wall or (lambda: 1000.0),
                            cache_s=cache_s)


# ===========================================================================
# the reader
# ===========================================================================
def test_missing_file_is_stale(tmp_path):
    r = _reader(tmp_path / "brain_state.json", Clock()).read()
    assert r["stale"] is True
    assert r["reason"] == "missing"
    assert r["state"] is None


def test_old_file_is_stale(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_live(p, written_at=1000.0)
    r = _reader(p, Clock(), wall=lambda: 1010.0).read()   # 10 s old
    assert r["stale"] is True
    assert r["reason"] == "old"
    assert r["state"] is None


def test_fresh_file_becomes_stale_as_it_ages(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_live(p, written_at=1000.0)
    clock = Clock()
    wall = {"t": 1000.5}
    reader = BrainStateReader(str(p), clock=clock, wall=lambda: wall["t"])
    assert reader.read()["stale"] is False
    wall["t"], clock.t = 1003.0, clock.t + 1.0           # 3 s later, cache expired
    assert reader.read()["reason"] == "old"


@pytest.mark.parametrize("payload", [
    "{not json",
    "[1, 2]",
    '{"version": 1}',
    '{"version": 1, "written_at": "later"}',
    '{"version": 1, "written_at": NaN}',
])
def test_malformed_file_is_stale_and_logged_once(tmp_path, caplog, payload):
    p = tmp_path / "brain_state.json"
    p.write_text(payload)
    clock = Clock()
    reader = _reader(p, clock)
    with caplog.at_level(logging.WARNING, logger="ui.brain_state"):
        first = reader.read()
        clock.t += 1.0                                   # a new real read, within 30 s
        second = reader.read()
    assert first["stale"] is True and first["reason"] == "malformed"
    assert second["stale"] is True
    warnings = [r for r in caplog.records if "brain state file" in r.getMessage()]
    assert len(warnings) == 1                            # rate limited
    assert payload not in warnings[0].getMessage()       # the content is not logged


def test_unsupported_version_is_stale(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_live(p, written_at=1000.0, version=99)
    r = _reader(p, Clock(), wall=lambda: 1000.0).read()
    assert r["stale"] is True and r["reason"] == "unsupported"


def test_directory_in_place_of_the_file_is_unreadable_not_a_crash(tmp_path):
    p = tmp_path / "brain_state.json"
    p.mkdir()
    r = _reader(p, Clock()).read()
    assert r["stale"] is True and r["reason"] == "unreadable"


def test_valid_file_is_included(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_live(p, written_at=1000.0, task="find the ball")
    r = _reader(p, Clock(), wall=lambda: 1000.4).read()
    assert r["stale"] is False
    assert r["reason"] == "ok"
    assert r["age_s"] == pytest.approx(0.4, abs=0.01)
    assert r["state"]["task"] == "find the ball"
    assert r["state"]["health"] == {"reflex_running": True}


def test_reads_are_cached_for_half_a_second(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_live(p, written_at=1000.0)
    clock = Clock()
    reader = _reader(p, clock, wall=lambda: 1000.0)
    reader.read()
    clock.t += 0.3
    reader.read()
    assert reader.reads == 1                             # served from the cache
    clock.t += 0.3                                       # 0.6 s after the first read
    reader.read()
    assert reader.reads == 2


def test_cached_value_is_returned_without_touching_the_file(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_live(p, written_at=1000.0, task="first")
    clock = Clock()
    reader = _reader(p, clock, wall=lambda: 1000.0)
    assert reader.read()["state"]["task"] == "first"
    _write_live(p, written_at=1000.0, task="second")     # the file changes...
    clock.t += 0.1
    assert reader.read()["state"]["task"] == "first"     # ...the cache does not, yet


def test_unconfigured_reader_result():
    assert unconfigured() == {"stale": True, "reason": "not configured", "age_s": None, "state": None}


# ===========================================================================
# the control hub's state push
# ===========================================================================
async def _no_bridge(cmd):
    return {"link_up": True, "control": {"drive": "ai", "camera": "ai"}}


def _hub(task_file, brain_state_file):
    return ControlHub(send=_no_bridge, task_file=str(task_file), on_driver_disconnect="stay_human",
                      timing=FAST, brain_state_file=brain_state_file)


def test_hub_push_has_the_brain_task_and_the_live_state(tmp_path):
    (tmp_path / "task.json").write_text(json.dumps({"task": "file task"}))
    live = tmp_path / "brain_state.json"
    _write_live(live, written_at=time.time(), task="live task")
    hub = _hub(tmp_path / "task.json", str(live))
    client = hub.connect()
    snap = asyncio.run(hub.snapshot(client))
    assert snap["brain"]["task"] == "file task"
    assert snap["brain"]["stale"] is False
    assert snap["brain"]["state"]["task"] == "live task"


def test_hub_push_marks_a_missing_brain_file_stale(tmp_path):
    hub = _hub(tmp_path / "task.json", str(tmp_path / "missing.json"))
    snap = asyncio.run(hub.snapshot(hub.connect()))
    assert snap["brain"]["stale"] is True
    assert snap["brain"]["reason"] == "missing"
    assert snap["brain"]["state"] is None
    assert snap["brain"]["task"] is None


def test_hub_push_without_a_configured_file_is_stale(tmp_path):
    hub = _hub(tmp_path / "task.json", None)
    snap = asyncio.run(hub.snapshot(hub.connect()))
    assert snap["brain"]["stale"] is True and snap["brain"]["reason"] == "not configured"


# ===========================================================================
# the websocket push, end to end
# ===========================================================================
def _client(tmp_path, brain_state_file):
    cfg = UIConfig(
        bridge_socket=str(tmp_path / "no-bridge.sock"),   # unreachable: reported, not raised
        bridge_timeout_s=0.2,
        task_file=str(tmp_path / "task.json"),
        brain_state_file=str(brain_state_file),
    )
    return TestClient(create_app(cfg, control_timing=FAST))


def _first_state(ws, limit=20):
    for _ in range(limit):
        msg = ws.receive_json()
        if msg.get("type") == "state":
            return msg
    raise AssertionError("no state push")


def test_websocket_push_includes_a_fresh_brain_state(tmp_path):
    live = tmp_path / "brain_state.json"
    _write_live(live, written_at=time.time(), task="ball")
    with _client(tmp_path, live) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            msg = _first_state(ws)
    assert msg["brain"]["stale"] is False
    assert msg["brain"]["state"]["task"] == "ball"


def test_websocket_push_marks_a_missing_brain_file_stale(tmp_path):
    with _client(tmp_path, tmp_path / "missing.json") as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            msg = _first_state(ws)
    assert msg["brain"]["stale"] is True
    assert msg["brain"]["state"] is None


def test_websocket_push_survives_a_malformed_brain_file(tmp_path):
    live = tmp_path / "brain_state.json"
    live.write_text("{broken")
    with _client(tmp_path, live) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            msg = _first_state(ws)
    assert msg["brain"]["stale"] is True
    assert msg["brain"]["reason"] == "malformed"


# ===========================================================================
# config: brain_state_file
# ===========================================================================
def test_brain_state_file_default():
    assert DEFAULT_BRAIN_STATE_FILE == "/run/tankie/brain_state.json"
    assert load_config(os.devnull).brain_state_file == DEFAULT_BRAIN_STATE_FILE


def test_brain_state_file_from_ui_yaml(tmp_path):
    p = tmp_path / "ui.yaml"
    p.write_text("brain_state_file: /run/other/state.json\n")
    assert load_config(str(p)).brain_state_file == "/run/other/state.json"


@pytest.mark.parametrize("body", [
    "brain_state_file: relative/state.json\n",
    "brain_state_file: ''\n",
    "brain_state_file: 42\n",
])
def test_brain_state_file_must_be_an_absolute_path(tmp_path, body):
    p = tmp_path / "ui.yaml"
    p.write_text(body)
    with pytest.raises(ConfigError):
        load_config(str(p))
