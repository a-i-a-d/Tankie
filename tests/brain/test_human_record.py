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
import stat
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
                speed=0, steer=0, pan=90, tilt=90, link_up=True):
    """The bridge's ``state`` reply (no ``ok`` key on success)."""
    return {
        "link_up": link_up,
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


PLENTY = 10 ** 12  # bytes of free space: the disk guard does not interfere


def _recorder(tmp_path, bridge, grabber=None, *, hz=2.0, max_mb=500, enabled=True,
              clock=None, disk_free=None, settled=True):
    """A recorder on a fake clock. ``settled`` starts the human session past the
    1 s settle window (the sampling-rule tests are not about the settle window;
    the settle tests build their recorder with ``settled=False``)."""
    rec = HumanDriveRecorder(
        grabber if grabber is not None else FakeGrabber(),
        _monitor(bridge),
        tmp_path / "brain",
        hz=hz,
        max_mb=max_mb,
        enabled=enabled,
        clock=clock if clock is not None else Clock(),
        disk_free=disk_free if disk_free is not None else (lambda p: PLENTY),
    )
    if settled:
        rec._human_since = float("-inf")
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
        "brain_state_file": str(tmp_path / "brain_state.json"),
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
    clock = Clock()
    rec = _recorder(tmp_path, bridge, clock=clock)
    assert rec.tick() is False
    bridge.state = state_reply(drive="human", speed=40)
    assert rec.tick() is False  # first human tick: the settle window starts here
    clock.t += 1.5              # and has passed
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
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", pan=10, tilt=10))
    rec = _recorder(tmp_path, bridge, clock=clock)
    assert rec.tick() is False  # idle, first human tick: pan/tilt (10, 10) remembered
    # The camera is moved under AI control (not recorded), then the human takes over.
    bridge.state = state_reply(drive="ai", pan=50, tilt=10)
    assert rec.tick() is False
    clock.t += 5.0  # past the settle window of the new human session
    bridge.state = state_reply(drive="human", pan=50, tilt=10)
    assert rec.tick() is False  # the move happened under AI, not by the human: skipped
    clock.t += 1.5              # the settle window of this session has passed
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
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, clock=clock)
    attempts = {"n": 0}

    def no_space(fd, data):
        attempts["n"] += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(human_record.os, "write", no_space)
    with caplog.at_level(logging.WARNING, logger="brain.human_record"):
        assert rec.tick() is False
        assert rec.tick() is False  # backing off: no second attempt, no raise
        assert rec.tick() is False
        clock.t += 31.0             # back-off over: one more attempt
        assert rec.tick() is False
    assert attempts["n"] == 2       # one per back-off window, not one per tick
    assert rec.status()["write_errors"] == 2
    assert rec.status()["skipped_backoff"] == 2
    assert _frames(tmp_path) == []  # the orphaned frame was removed
    # rate-limited: failures within the log interval -> one warning
    assert sum("write failed" in r.getMessage() for r in caplog.records) == 1


def test_write_error_triggers_backoff_and_no_reencode(tmp_path, monkeypatch):
    """After ENOSPC the next ticks do not even read or encode a frame."""
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", speed=10))

    class CountingGrabber(FakeGrabber):
        reads = 0

        def read_latest(self):
            CountingGrabber.reads += 1
            return super().read_latest()

    rec = _recorder(tmp_path, bridge, grabber=CountingGrabber(), clock=clock)

    def no_space(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(human_record.os, "write", no_space)
    assert rec.tick() is False
    reads_after_error = CountingGrabber.reads
    for _ in range(5):
        assert rec.tick() is False
    assert CountingGrabber.reads == reads_after_error  # no frame grabbed during back-off


def test_write_error_recovers_when_space_returns(tmp_path, monkeypatch):
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, clock=clock)
    real_write = os.write
    calls = {"n": 0}

    def flaky(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.ENOSPC, "full")
        return real_write(fd, data)

    monkeypatch.setattr(human_record.os, "write", flaky)
    assert rec.tick() is False
    clock.t += 31.0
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


# ===========================================================================
# follow-up: startup can't deadlock or block the brain
# ===========================================================================
def _run_bounded(fn, timeout_s=5.0):
    """Run ``fn`` in a daemon thread; return True if it finished in time."""
    done = threading.Event()

    def runner():
        fn()
        done.set()

    threading.Thread(target=runner, name="bounded-call", daemon=True).start()
    return done.wait(timeout_s)


def test_start_returns_when_the_size_scan_fails(tmp_path, monkeypatch):
    """The scan logs on OSError (via _log_rate, which takes the lock). It used to run
    under the lock, so start() deadlocked. It must return promptly."""
    (tmp_path / "brain" / FRAMES_DIR_NAME).mkdir(parents=True)
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, settled=False)

    def unreadable(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(human_record.os, "scandir", unreadable)
    assert _run_bounded(rec.start, timeout_s=5.0), "start() hung on the size scan"
    try:
        assert rec.status()["enabled"] is True
        # the recorder still runs; a failed scan just means "count what we know"
        monkeypatch.undo()
        assert rec.tick() is False  # not settled yet: the settle window
    finally:
        rec.stop()


def test_brain_start_is_not_blocked_by_the_recorder(tmp_path, monkeypatch):
    """A recorder whose start() raises must not stop the brain from starting."""
    class RaisingRecorder:
        def start(self):
            raise RuntimeError("recorder start exploded")

        def stop(self):
            pass

    class StartCountingGrabber(FakeGrabber):
        starts = 0

        def start(self):
            StartCountingGrabber.starts += 1

        def stop(self):
            pass

    recorder = RaisingRecorder()
    brain = Brain(_cfg(tmp_path), bridge=FakeBridge(), grabber=StartCountingGrabber(),
                  localai=FakeLocalAI(), task_queue=TaskQueue(),
                  pending_action=PendingAction(), recorder=recorder)
    assert _run_bounded(brain.start, timeout_s=5.0), "Brain.start() blocked"
    try:
        assert StartCountingGrabber.starts == 1
        assert brain._task_poller is not None and brain._task_poller.is_alive()
        assert not any(c is recorder for c in brain._started_order)
    finally:
        brain.stop()


def test_brain_start_with_real_recorder_and_unreadable_frames_dir(tmp_path, monkeypatch):
    """The real recorder path: an unreadable frames directory must not hang Brain.start()."""
    (tmp_path / "brain" / FRAMES_DIR_NAME).mkdir(parents=True)

    def unreadable(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(human_record.os, "scandir", unreadable)
    brain = Brain(_cfg(tmp_path, record_human_drive=True), bridge=FakeBridge(),
                  grabber=FakeGrabber(), localai=FakeLocalAI(),
                  task_queue=TaskQueue(), pending_action=PendingAction())
    assert _run_bounded(brain.start, timeout_s=5.0), "Brain.start() hung"
    try:
        assert brain._recorder in brain._started_order
    finally:
        monkeypatch.undo()
        brain.stop()


# ===========================================================================
# follow-up: free-space floor
# ===========================================================================
def test_low_free_space_pauses_and_resumes(tmp_path, caplog):
    clock = Clock()
    free = {"bytes": 100 * _MB}
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, clock=clock,
                    disk_free=lambda p: free["bytes"])  # floor: the 200 MB default
    with caplog.at_level(logging.WARNING, logger="brain.human_record"):
        for _ in range(3):
            assert rec.tick() is False          # paused: 100 MB < 200 MB floor
            clock.t += 11.0                     # the space check is re-measured each 10 s
    st = rec.status()
    assert st["low_space"] is True and st["skipped_low_space"] == 3
    assert _lines(tmp_path) == [] and _frames(tmp_path) == []
    assert sum("paused" in r.getMessage() for r in caplog.records) == 1  # logged once

    free["bytes"] = 500 * _MB
    clock.t += 11.0
    assert rec.tick() is True                   # space is back: recording resumes
    assert rec.status()["low_space"] is False
    assert sum("resumed" in r.getMessage() for r in caplog.records) == 1
    assert len(_lines(tmp_path)) == 1


def test_free_space_is_measured_on_an_interval_not_every_tick(tmp_path):
    clock = Clock()
    calls = {"n": 0}

    def free(p):
        calls["n"] += 1
        return PLENTY

    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, clock=clock, disk_free=free)
    for _ in range(5):
        rec.tick()
        clock.t += 1.0
    assert calls["n"] == 1  # 5 s of ticks, one measurement


def test_unmeasurable_free_space_does_not_stop_recording(tmp_path):
    def broken(p):
        raise OSError("statvfs failed")

    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, disk_free=broken)
    assert rec.tick() is True


def test_min_free_mb_zero_disables_the_floor(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = HumanDriveRecorder(FakeGrabber(), _monitor(bridge), tmp_path / "brain",
                             min_free_mb=0, enabled=True, disk_free=lambda p: 1,
                             clock=Clock())
    rec._human_since = float("-inf")
    assert rec.tick() is True


# ===========================================================================
# follow-up: label freshness (link, settle window)
# ===========================================================================
def test_link_down_records_nothing(tmp_path):
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", speed=40, link_up=False))
    rec = _recorder(tmp_path, bridge, clock=clock)
    assert rec.tick() is False
    assert rec.tick() is False
    assert _lines(tmp_path) == [] and _frames(tmp_path) == []
    assert rec.status()["skipped_link_down"] == 2
    bridge.state = state_reply(drive="human", speed=40, link_up=True)
    # #196 follow-up: the settle window restarts after a link flap, so the
    # first tick back is still settling; recording resumes once it passes.
    assert rec.tick() is False
    clock.t += 1.1
    assert rec.tick() is True                   # link back and settled: recording resumes


def test_link_flag_is_parsed_into_the_snapshot():
    from brain.control_modes import parse_control_state

    assert parse_control_state(state_reply(link_up=True)).link_up is True
    assert parse_control_state(state_reply(link_up=False)).link_up is False
    no_flag = state_reply()
    del no_flag["link_up"]
    assert parse_control_state(no_flag).link_up is False  # missing = not known to be up
    assert parse_control_state(None).link_up is False


def test_first_second_after_a_switch_to_human_records_nothing(tmp_path):
    """The last_state speed may still be the AI's for up to ~1 s after the switch."""
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="ai", speed=40))
    rec = _recorder(tmp_path, bridge, clock=clock, settled=False)
    assert rec.tick() is False                  # AI in control
    bridge.state = state_reply(drive="human", speed=40)   # switch; last_state still AI's
    assert rec.tick() is False                  # first human tick: settling
    clock.t += 0.5
    assert rec.tick() is False                  # still inside the 1 s window
    clock.t += 0.6
    assert rec.tick() is True                   # 1.1 s after the switch: labels are human's
    assert len(_lines(tmp_path)) == 1
    assert rec.status()["skipped_settling"] == 2


def test_settle_window_restarts_for_each_human_session(tmp_path):
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", speed=40))
    rec = _recorder(tmp_path, bridge, clock=clock, settled=False)
    rec.tick()
    clock.t += 2.0
    assert rec.tick() is True
    bridge.state = state_reply(drive="ai", speed=40)
    rec.tick()
    bridge.state = state_reply(drive="human", speed=40)
    assert rec.tick() is False                  # a new session: settle again


# ===========================================================================
# follow-up: file permissions
# ===========================================================================
def test_frames_dir_and_files_are_private(tmp_path):
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is True
    d = tmp_path / "brain" / FRAMES_DIR_NAME
    line = _lines(tmp_path)[0]
    frame = d / line["frame"]
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(frame).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "brain" / JSONL_NAME).st_mode) == 0o600


def test_wide_existing_frames_dir_and_jsonl_are_tightened(tmp_path):
    d = tmp_path / "brain" / FRAMES_DIR_NAME
    d.mkdir(parents=True)
    os.chmod(d, 0o755)
    jsonl = tmp_path / "brain" / JSONL_NAME
    jsonl.write_text("")
    os.chmod(jsonl, 0o644)
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge)
    assert rec.tick() is True
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(jsonl).st_mode) == 0o600


# ===========================================================================
# follow-up: config key record_human_min_free_mb
# ===========================================================================
def test_min_free_mb_default_env_and_validation(tmp_path):
    assert BrainConfig().record_human_min_free_mb == 200
    assert load_config(path=tmp_path / "x.yaml", env={}).record_human_min_free_mb == 200
    c = load_config(path=tmp_path / "x.yaml", env={"TANKIE_RECORD_HUMAN_MIN_FREE_MB": "50"})
    assert c.record_human_min_free_mb == 50
    c = load_config(path=tmp_path / "x.yaml", env={"TANKIE_RECORD_HUMAN_MIN_FREE_MB": "-1"})
    assert c.record_human_min_free_mb == 200
    c = load_config(path=tmp_path / "x.yaml", env={"TANKIE_RECORD_HUMAN_MIN_FREE_MB": "lots"})
    assert c.record_human_min_free_mb == 200


# ===========================================================================
# #210 follow-up: settle window after a link flap and during a back-off
# ===========================================================================
def test_link_flap_restarts_the_settle_window(tmp_path):
    """A link flap restarts the settle window, so the first second back is not recorded.

    last_state can lag the flap by about a second. Before the fix the first tick
    after the link returned recorded at once (the settle clock was not reset).
    """
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", speed=40))
    rec = _recorder(tmp_path, bridge, clock=clock, settled=False)
    assert rec.tick() is False                  # first human tick: the settle clock starts
    clock.t += 1.1
    assert rec.tick() is True                   # settled: recorded
    bridge.state = state_reply(drive="human", speed=40, link_up=False)
    assert rec.tick() is False                  # the flap
    clock.t += 0.2
    bridge.state = state_reply(drive="human", speed=40, link_up=True)
    assert rec.tick() is False                  # link back, but settling again
    clock.t += 0.5
    assert rec.tick() is False                  # still inside the 1 s window
    clock.t += 0.6
    assert rec.tick() is True                   # 1.3 s after the link came back
    assert len(_lines(tmp_path)) == 2
    # settling ticks: the first human tick, the tick the link came back, and the one inside the window
    assert rec.status()["skipped_settling"] == 3


def test_human_ai_human_toggle_during_backoff_restarts_settle(tmp_path, monkeypatch):
    """A human -> ai -> human toggle inside a write back-off resets the settle window.

    The back-off check used to return before the mode read, so the toggle was
    never seen. The new human session then looked old: the first tick after the
    back-off recorded at once, although last_state can still be the AI's. The
    session below starts 0.6 s before the back-off ends, so only the reset
    makes that tick settle.
    """
    clock = Clock()
    bridge = FakeBridge(state_reply(drive="human", speed=10))
    rec = _recorder(tmp_path, bridge, clock=clock, settled=False)
    assert rec.tick() is False                  # first human tick: the settle clock starts
    clock.t += 1.1

    def no_space(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(human_record.os, "write", no_space)
    assert rec.tick() is False                  # write fails: back-off starts now
    monkeypatch.undo()
    write_failed_at = clock.t
    assert rec.status()["backoff"] is True

    clock.t = write_failed_at + human_record._BACKOFF_S - 0.5
    bridge.state = state_reply(drive="ai", speed=10)
    assert rec.tick() is False                  # toggled to ai, still inside the back-off
    clock.t += 0.1
    bridge.state = state_reply(drive="human", speed=10)
    assert rec.tick() is False                  # human again: a new session starts settling
    clock.t += 0.7                              # back-off over; only 0.7 s into the session
    assert rec.status()["backoff"] is False
    assert rec.tick() is False                  # settle window still open: nothing recorded
    clock.t += 0.5
    assert rec.tick() is True                   # 1.2 s into the session: recorded
