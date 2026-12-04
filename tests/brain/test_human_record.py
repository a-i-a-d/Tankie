"""Offline tests for optional recording of human driving (issue #196).

Run from the repo root:  ``pytest tests/brain/ -q``

Decision A10 (#187): recording is configurable and off by default. These tests
use fakes only (no camera, no bridge, no tank, no VLM) and cover:

  * config: ``record_human_drive`` (default off), ``record_human_hz``,
    ``record_human_max_mb``: the YAML default, env vars and validation;
  * recording only with the setting on and drive ``human``;
  * the sampling rule (idle ticks are skipped);
  * no bridge command and no VLM call while recording (only ``state`` reads);
  * the size limit (stop, no rotation) and the bytes already on disk;
  * write, grab and encode failures: handled, logged at a limited rate, no crash;
  * the schema round trip and its validation;
  * Brain wiring: built only when on, stopped with the brain, shown in state().
"""

from __future__ import annotations

import errno
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from brain import human_record
from brain.brain import Brain
from brain.config import BrainConfig, default_config_path, load_config
from brain.control_modes import ControlModeMonitor
from brain.human_record import (
    FRAMES_DIR_NAME,
    JSONL_NAME,
    RECORD_FRAME_MAX_WIDTH,
    HumanDriveRecorder,
    keep_sample,
)
from brain.pending_action import PendingAction
from brain.schemas import HumanDriveSample
from brain.task_queue import TaskQueue

_MB = 1024 * 1024


# ===========================================================================
# fakes
# ===========================================================================
def state_reply(drive="human", camera="ai", *, maintenance=False,
                speed=0, steer=0, pan=90, tilt=90):
    """The bridge's ``state`` reply (no ``ok`` key on success)."""
    return {
        "link_up": True,
        "maintenance": maintenance,
        "control": {"drive": drive, "camera": camera},
        "last_state": {"speed": speed, "steer": steer, "pan": pan, "tilt": tilt},
    }


class FakeBridge:
    """Answers ``state`` from ``self.state``; records every other command."""

    def __init__(self, state=None):
        self.state = state if state is not None else state_reply()
        self.commands = []   # every send, including state reads
        self.raise_on_state = None

    def send(self, cmd):
        self.commands.append(dict(cmd))
        if cmd.get("cmd") == "state":
            if self.raise_on_state is not None:
                raise self.raise_on_state
            return self.state
        return {"ok": True}

    def sent_commands(self):
        return [c for c in self.commands if c.get("cmd") != "state"]


class FakeGrabber:
    """Returns a frame: a numpy image (JPEG via cv2) or raw bytes, or None."""

    def __init__(self, frame="image", width=64):
        self.frame = frame
        self.width = width

    def read_latest(self):
        if self.frame is None:
            return None
        if self.frame == "image":
            return np.full((48, self.width, 3), 128, dtype=np.uint8)
        return self.frame


class FakeLocalAI:
    def __init__(self):
        self.calls = 0

    def chat(self, *a, **k):
        self.calls += 1
        return {"ok": True, "raw": "{}"}

    def detect(self, *a, **k):
        self.calls += 1
        return {"ok": True, "detections": []}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _monitor(bridge):
    # poll_s=0: every current() re-reads the bridge, so each tick sees the
    # bridge's current state.
    return ControlModeMonitor(bridge, poll_s=0.0, clock=Clock())


def _recorder(tmp_path, bridge, grabber=None, *, hz=2.0, max_mb=500, enabled=True):
    rec = HumanDriveRecorder(
        grabber if grabber is not None else FakeGrabber(),
        _monitor(bridge),
        tmp_path / "brain",
        hz=hz,
        max_mb=max_mb,
        enabled=enabled,
        clock=Clock(),
    )
    return rec


def _lines(tmp_path):
    p = tmp_path / "brain" / JSONL_NAME
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x]


def _frames(tmp_path):
    d = tmp_path / "brain" / FRAMES_DIR_NAME
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _cfg(tmp_path, **over):
    base = {
        "task_file": str(tmp_path / "task.json"),
        "state_file": str(tmp_path / "state.json"),
        "data_log_dir": str(tmp_path / "brain"),
    }
    base.update(over)
    return BrainConfig(**{**BrainConfig().__dict__, **base})


# ===========================================================================
# config: record_human_drive / record_human_hz / record_human_max_mb
# ===========================================================================
def test_recording_is_off_by_default(tmp_path):
    assert BrainConfig().record_human_drive is False
    assert BrainConfig().record_human_hz == 2.0
    assert BrainConfig().record_human_max_mb == 500
    c = load_config(path=tmp_path / "missing.yaml", env={})
    assert c.record_human_drive is False


def test_shipped_brain_yaml_has_recording_off():
    c = load_config(path=default_config_path(), env={})
    assert c.record_human_drive is False
    assert c.record_human_hz == 2
    assert c.record_human_max_mb == 500


def test_recording_keys_are_in_config_dict():
    d = BrainConfig().to_dict()
    assert d["record_human_drive"] is False
    assert d["record_human_hz"] == 2.0
    assert d["record_human_max_mb"] == 500


def test_recording_keys_from_yaml(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("record_human_drive: true\nrecord_human_hz: 1.5\nrecord_human_max_mb: 64\n")
    c = load_config(path=y, env={})
    assert c.record_human_drive is True
    assert c.record_human_hz == 1.5
    assert c.record_human_max_mb == 64


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " On "])
def test_record_human_drive_env_on(tmp_path, value):
    c = load_config(path=tmp_path / "x.yaml", env={"TANKIE_RECORD_HUMAN_DRIVE": value})
    assert c.record_human_drive is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_record_human_drive_env_off_overrides_yaml(tmp_path, value):
    y = tmp_path / "brain.yaml"
    y.write_text("record_human_drive: true\n")
    c = load_config(path=y, env={"TANKIE_RECORD_HUMAN_DRIVE": value})
    assert c.record_human_drive is False


def test_record_human_env_numbers(tmp_path):
    c = load_config(path=tmp_path / "x.yaml", env={
        "TANKIE_RECORD_HUMAN_HZ": "4", "TANKIE_RECORD_HUMAN_MAX_MB": "128"})
    assert c.record_human_hz == 4.0
    assert c.record_human_max_mb == 128


@pytest.mark.parametrize("yaml_value", ["maybe", "[true]", "2"])
def test_record_human_drive_non_bool_is_off(tmp_path, yaml_value, caplog):
    y = tmp_path / "brain.yaml"
    y.write_text(f"record_human_drive: {yaml_value}\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(path=y, env={})
    assert c.record_human_drive is False
    assert any("record_human_drive" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("value", ["0", "-1", "11", "nan", "fast"])
def test_record_human_hz_out_of_range_uses_default(tmp_path, value):
    c = load_config(path=tmp_path / "x.yaml", env={"TANKIE_RECORD_HUMAN_HZ": value})
    assert c.record_human_hz == 2.0


@pytest.mark.parametrize("value", ["0", "-5", "abc"])
def test_record_human_max_mb_invalid_uses_default(tmp_path, value):
    c = load_config(path=tmp_path / "x.yaml", env={"TANKIE_RECORD_HUMAN_MAX_MB": value})
    assert c.record_human_max_mb == 500


# ===========================================================================
# recorder: gating (setting and drive mode)
# ===========================================================================
def test_disabled_recorder_writes_nothing(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=40))
    rec = _recorder(tmp_path, bridge, enabled=False)
    rec.start()  # no-op when disabled
    assert rec.tick() is False
    assert _lines(tmp_path) == []
    assert not (tmp_path / "brain").exists()


def test_records_only_when_drive_is_human(tmp_path):
    bridge = FakeBridge(state_reply(drive="ai", speed=40))
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is False
    bridge.state = state_reply(drive="human", speed=40)
    assert rec.tick() is True
    assert len(_lines(tmp_path)) == 1


def test_no_record_when_bridge_unreadable(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=40))
    bridge.raise_on_state = OSError("socket gone")
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is False
    bridge.raise_on_state = None
    bridge.state = {"ok": False, "error": "bridge unreachable"}
    assert rec.tick() is False
    assert _lines(tmp_path) == []


def test_recording_stops_when_drive_returns_to_ai(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=40))
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is True
    bridge.state = state_reply(drive="ai", speed=40)
    assert rec.tick() is False
    assert rec.status()["recording"] is False
    assert len(_lines(tmp_path)) == 1


def test_first_human_tick_after_switch_is_not_a_camera_move(tmp_path):
    """Leaving human forgets the camera position: the next human tick starts fresh."""
    bridge = FakeBridge(state_reply(drive="human", pan=10, tilt=10))
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is False  # idle, first human tick: pan/tilt (10, 10) remembered
    # The camera is moved under AI control (not recorded), then the human takes over.
    bridge.state = state_reply(drive="ai", pan=50, tilt=10)
    assert rec.tick() is False
    bridge.state = state_reply(drive="human", pan=50, tilt=10)
    assert rec.tick() is False  # the move happened under AI, not by the human: skipped
    bridge.state = state_reply(drive="human", pan=60, tilt=10)
    assert rec.tick() is True   # a real human camera move from here on


# ===========================================================================
# recorder: the sampling rule
# ===========================================================================
@pytest.mark.parametrize("speed,steer,pt,prev,expected", [
    (0, 0, (90, 90), (90, 90), False),     # idle, camera at rest: skipped
    (0, 0, (90, 90), None, False),         # first human tick: no move
    (40, 0, (90, 90), (90, 90), True),     # driving
    (0, -60, (90, 90), (90, 90), True),    # steering in place
    (0, 0, (95, 90), (90, 90), True),      # camera pan moved
    (0, 0, (90, 80), (90, 90), True),      # camera tilt moved
    (None, None, (None, None), (None, None), False),  # no state at all
])
def test_keep_sample_rule(speed, steer, pt, prev, expected):
    assert keep_sample(speed, steer, pt, prev) is expected


def test_idle_samples_are_skipped(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=0, steer=0, pan=90, tilt=90))
    rec = _recorder(tmp_path, bridge)
    results = [rec.tick() for _ in range(5)]
    assert results == [False] * 5
    assert _lines(tmp_path) == []
    assert _frames(tmp_path) == []
    assert rec.status()["skipped_idle"] == 5


def test_driving_and_camera_moves_are_recorded(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=0, pan=90, tilt=90))
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is False            # idle
    bridge.state = state_reply(drive="human", speed=30, steer=-20, pan=90, tilt=90)
    assert rec.tick() is True             # driving
    bridge.state = state_reply(drive="human", speed=0, steer=0, pan=100, tilt=90)
    assert rec.tick() is True             # camera moved, tank stopped
    bridge.state = state_reply(drive="human", speed=0, steer=0, pan=100, tilt=90)
    assert rec.tick() is False            # now idle again
    lines = _lines(tmp_path)
    assert [(l["speed"], l["steer"], l["pan"]) for l in lines] == [(30, -20, 90), (0, 0, 100)]


# ===========================================================================
# recorder: content of a sample (format)
# ===========================================================================
def test_sample_has_frame_command_pose_time_and_modes(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", camera="human", maintenance=True,
                                    speed=35, steer=-12, pan=70, tilt=110))
    rec = _recorder(tmp_path, bridge)
    before = datetime.now(timezone.utc)
    assert rec.tick() is True
    line = _lines(tmp_path)[0]
    assert set(line) == {"ts", "frame", "speed", "steer", "pan", "tilt",
                         "drive_mode", "camera_mode", "maintenance"}
    assert line["speed"] == 35 and line["steer"] == -12
    assert line["pan"] == 70 and line["tilt"] == 110
    assert line["drive_mode"] == "human" and line["camera_mode"] == "human"
    assert line["maintenance"] is True
    ts = datetime.fromisoformat(line["ts"])
    assert ts.tzinfo is not None and ts >= before.replace(microsecond=0)
    # the frame file exists, next to the JSONL, and is a JPEG
    frame_path = tmp_path / "brain" / FRAMES_DIR_NAME / line["frame"]
    assert frame_path.is_file()
    assert frame_path.read_bytes()[:2] == b"\xff\xd8"


def test_wide_frame_is_scaled_down(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, grabber=FakeGrabber(width=RECORD_FRAME_MAX_WIDTH * 2))
    assert rec.tick() is True
    import cv2
    name = _lines(tmp_path)[0]["frame"]
    img = cv2.imread(str(tmp_path / "brain" / FRAMES_DIR_NAME / name))
    assert img.shape[1] == RECORD_FRAME_MAX_WIDTH


def test_jsonl_lines_round_trip_through_the_schema(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=-25, steer=40, pan=0, tilt=180))
    rec = _recorder(tmp_path, bridge)
    rec.tick()
    raw = (tmp_path / "brain" / JSONL_NAME).read_text().splitlines()
    assert len(raw) == 1
    parsed = HumanDriveSample.model_validate_json(raw[0])
    assert parsed.speed == -25 and parsed.tilt == 180
    assert HumanDriveSample.model_validate_json(parsed.model_dump_json()) == parsed


# ===========================================================================
# recorder: no bridge commands, no VLM calls
# ===========================================================================
def test_recording_sends_no_commands_to_the_bridge(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=50, steer=30, pan=60, tilt=60))
    rec = _recorder(tmp_path, bridge)
    for i in range(4):
        bridge.state = state_reply(drive="human", speed=50, steer=30, pan=60 + i, tilt=60)
        rec.tick()
    assert len(_lines(tmp_path)) == 4
    assert bridge.sent_commands() == []
    assert all(c["cmd"] == "state" for c in bridge.commands)


def test_brain_recording_makes_no_vlm_call_and_sends_no_drive(tmp_path):
    """Through the real Brain wiring: recording while human, nothing else runs."""
    bridge = FakeBridge(state_reply(drive="human", speed=50, pan=60, tilt=60))
    localai = FakeLocalAI()
    brain = Brain(
        _cfg(tmp_path, record_human_drive=True, record_human_hz=50.0),
        bridge=bridge,
        grabber=FakeGrabber(),
        localai=localai,
        task_queue=TaskQueue(),
        pending_action=PendingAction(),
    )
    brain.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(_lines(tmp_path)) < 3:
            time.sleep(0.02)
    finally:
        brain.stop()
    assert len(_lines(tmp_path)) >= 3
    assert localai.calls == 0
    assert bridge.sent_commands() == []  # only state reads: no drive, no pan/tilt, no stop


# ===========================================================================
# recorder: the size limit
# ===========================================================================
def test_size_limit_stops_recording_without_rotating(tmp_path, caplog):
    blob = b"\xff\xd8" + b"x" * (600 * 1024)  # ~600 KB "JPEG"
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, grabber=FakeGrabber(frame=blob), max_mb=1)
    with caplog.at_level(logging.WARNING, logger="brain.human_record"):
        assert rec.tick() is True            # 600 KB: fits in 1 MB
        assert rec.tick() is False           # would exceed 1 MB: refused
        assert rec.tick() is False           # stays stopped
    st = rec.status()
    assert st["full"] is True and st["recording"] is False
    assert st["samples"] == 1
    assert len(_lines(tmp_path)) == 1        # the first sample is kept (no rotation)
    assert len(_frames(tmp_path)) == 1
    assert sum(r.levelno == logging.WARNING for r in caplog.records) == 1  # logged once


def test_existing_files_count_toward_the_limit(tmp_path):
    """A restart must not reset the budget: bytes already on disk count."""
    (tmp_path / "brain" / FRAMES_DIR_NAME).mkdir(parents=True)
    (tmp_path / "brain" / FRAMES_DIR_NAME / "old.jpg").write_bytes(b"\xff\xd8" * (_MB // 2))
    jsonl = tmp_path / "brain" / JSONL_NAME
    jsonl.write_bytes(b"{}\n" * (_MB // 4))  # 0.5 MB of (pre-existing) lines
    before = jsonl.stat().st_size
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, grabber=FakeGrabber(frame=b"\xff\xd8" + b"y" * 400_000), max_mb=1)
    rec.start()
    try:
        assert rec.tick() is False  # ~0.75 MB already there + 0.4 MB > 1 MB
    finally:
        rec.stop()
    assert rec.status()["full"] is True
    assert jsonl.stat().st_size == before  # nothing appended
    assert _frames(tmp_path) == ["old.jpg"]  # and no new frame stored


# ===========================================================================
# recorder: failures are handled, logged at a limited rate, never crash
# ===========================================================================
def test_write_error_is_handled_and_leaves_no_partial_files(tmp_path, monkeypatch, caplog):
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge)

    def no_space(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(human_record.os, "write", no_space)
    with caplog.at_level(logging.WARNING, logger="brain.human_record"):
        assert rec.tick() is False
        assert rec.tick() is False  # the second failure does not raise either
    assert rec.status()["write_errors"] == 2
    assert _frames(tmp_path) == []  # the orphaned frame was removed
    # rate-limited: two failures within the interval -> one warning
    assert sum("write failed" in r.getMessage() for r in caplog.records) == 1


def test_write_error_recovers_when_space_returns(tmp_path, monkeypatch):
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge)
    real_write = os.write
    calls = {"n": 0}

    def flaky(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.ENOSPC, "full")
        return real_write(fd, data)

    monkeypatch.setattr(human_record.os, "write", flaky)
    assert rec.tick() is False
    assert rec.tick() is True
    assert len(_lines(tmp_path)) == 1


def test_missing_camera_frame_is_skipped(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, grabber=FakeGrabber(frame=None))
    assert rec.tick() is False
    assert rec.status()["skipped_no_frame"] == 1
    assert _lines(tmp_path) == []


def test_grabber_and_mode_exceptions_do_not_escape(tmp_path):
    class BadGrabber:
        def read_latest(self):
            raise RuntimeError("camera exploded")

    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, grabber=BadGrabber())
    assert rec.tick() is False

    class BadModes:
        def current(self):
            raise RuntimeError("modes exploded")

    rec2 = HumanDriveRecorder(FakeGrabber(), BadModes(), tmp_path / "b2", enabled=True)
    assert rec2.tick() is False


def test_unencodable_frame_is_skipped(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, grabber=FakeGrabber(frame=object()))
    assert rec.tick() is False
    assert _lines(tmp_path) == []


def test_out_of_range_state_is_skipped_not_written(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=10, tilt=200))
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is False
    assert _lines(tmp_path) == []
    assert _frames(tmp_path) == []


def test_thread_starts_and_stops_with_the_brain(tmp_path):
    bridge = FakeBridge(state_reply(drive="ai"))
    rec = _recorder(tmp_path, bridge, hz=50.0)
    rec.start()
    names = [t.name for t in threading.enumerate()]
    assert "human-drive-record" in names
    rec.stop()
    rec.stop()  # idempotent
    assert "human-drive-record" not in [t.name for t in threading.enumerate()]


# ===========================================================================
# schema
# ===========================================================================
def _sample(**over):
    base = dict(ts=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
                frame="1765000000000-abcd1234.jpg", speed=30, steer=-10,
                pan=90, tilt=45, drive_mode="human", camera_mode="ai",
                maintenance=False)
    base.update(over)
    return base


def test_human_drive_sample_round_trip():
    s = HumanDriveSample(**_sample())
    line = s.model_dump_json()
    assert "\n" not in line
    assert HumanDriveSample.model_validate_json(line) == s


def test_human_drive_sample_allows_unknown_speed_and_pose():
    s = HumanDriveSample(**_sample(speed=None, steer=None, pan=None, tilt=None,
                                   camera_mode=None))
    assert HumanDriveSample.model_validate_json(s.model_dump_json()) == s


@pytest.mark.parametrize("over", [
    {"bogus": 1},                       # extra key
    {"frame": "../../etc/passwd.jpg"},  # a path, not a bare name
    {"frame": "x.png"},                 # not a JPEG name
    {"speed": 256},
    {"steer": -256},
    {"pan": 181},
    {"tilt": -1},
    {"drive_mode": None},
])
def test_human_drive_sample_rejects_bad_input(over):
    with pytest.raises(ValidationError):
        HumanDriveSample(**_sample(**over))


# ===========================================================================
# Brain wiring
# ===========================================================================
def test_brain_builds_no_recorder_when_off(tmp_path):
    brain = Brain(_cfg(tmp_path), bridge=FakeBridge(), grabber=FakeGrabber(),
                  localai=FakeLocalAI(), task_queue=TaskQueue(),
                  pending_action=PendingAction())
    assert brain._recorder is None
    brain.start()
    brain.stop()
    st = brain.state()
    assert st["human_recording"] == {"enabled": False}
    assert st["config"]["record_human_drive"] is False


def test_brain_builds_and_stops_recorder_when_on(tmp_path):
    brain = Brain(_cfg(tmp_path, record_human_drive=True), bridge=FakeBridge(),
                  grabber=FakeGrabber(), localai=FakeLocalAI(),
                  task_queue=TaskQueue(), pending_action=PendingAction())
    assert isinstance(brain._recorder, HumanDriveRecorder)
    brain.start()
    assert brain._recorder in brain._started_order
    st = brain.state()["human_recording"]
    assert st["enabled"] is True and st["samples"] == 0
    brain.stop()
    assert "human-drive-record" not in [t.name for t in threading.enumerate()]


def test_brain_with_recording_on_but_no_camera_does_not_record(tmp_path, caplog, monkeypatch):
    # grabber=None means "build the real one" in Brain; stub the build to get None.
    monkeypatch.setattr(Brain, "_build_grabber", lambda self: None)
    with caplog.at_level(logging.WARNING, logger="brain.brain"):
        brain = Brain(_cfg(tmp_path, record_human_drive=True), bridge=FakeBridge(),
                      grabber=None, localai=FakeLocalAI(), task_queue=TaskQueue(),
                      pending_action=PendingAction())
    assert brain._recorder is None
    assert any("human-drive recording" in r.getMessage() for r in caplog.records)
