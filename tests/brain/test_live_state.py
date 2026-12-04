"""Offline tests for the brain's live state file (issue #210).

Run from the repo root:  ``pytest tests/brain/ -q``

The brain writes ``Brain.state()`` atomically to ``brain_state_file`` at most
every 500 ms, and soon after a change. These tests cover:

  * the atomic write (same-directory temp file, ``os.replace``, mode 0644, no
    temp file left behind) and the file content (``version``, ``written_at``);
  * JSON safety (datetimes, pydantic models, enums, NaN, sets);
  * redaction of credential-like keys;
  * the reader: missing, old, malformed, unsupported and fresh files;
  * the rate limit and the dirty flag (a change is written soon, bursts are not);
  * a write error: no exception, logged once per interval;
  * the snapshot fields (pending action + age, last VLM decision, health);
  * the DeliberationLoop's last decision (ok, VLM failure, malformed reply);
  * the config key (default, env, yaml, validation).

Fakes only: no bridge, no camera, no LocalAI, no tank.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
import logging
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from brain import brain as brain_mod
from brain import live_state
from brain.brain import Brain
from brain.config import BrainConfig, load_config
from brain.deliberate import DeliberationLoop
from brain.live_state import (
    FRESH_MAX_AGE_S,
    SCHEMA_VERSION,
    read_live_state,
    redact,
    to_jsonable,
    write_live_state,
)
from brain.pending_action import PendingAction
from brain.schemas import Action
from brain.task_queue import TaskQueue


# ===========================================================================
# fakes
# ===========================================================================
class FakeBridge:
    """Answers ``state`` with a readable human-drive reading, and counts sends."""

    def __init__(self, drive="ai"):
        self.drive = drive
        self.sent = 0
        self.state_reads = 0

    def send(self, cmd):
        if cmd.get("cmd") == "state":
            self.state_reads += 1
            return {"control": {"drive": self.drive, "camera": "ai"},
                    "maintenance": False, "link_up": True,
                    "last_state": {"speed": 0, "steer": 0, "pan": 90, "tilt": 90}}
        self.sent += 1
        return {"ok": True}


class FakeGrabber:
    def read_latest(self):
        return None

    def read_sequence(self, n=4):
        return [b"\xff\xd8fake-jpeg"]


class FakeLocalAI:
    def __init__(self, reply=None):
        self.reply = reply if reply is not None else {"ok": True, "raw": "{}"}
        self.calls = 0

    def chat(self, *a, **k):
        self.calls += 1
        return self.reply

    def close(self):
        pass


class FakeReflex:
    last_result = None

    def start(self):
        pass

    def stop(self):
        pass


class FakeDeliberation:
    def __init__(self, decision=None):
        self._decision = decision

    @property
    def last_decision(self):
        return self._decision

    def start(self):
        pass

    def stop(self):
        pass


def _cfg(tmp_path, **over) -> BrainConfig:
    base = {
        "task_file": str(tmp_path / "task.json"),
        "state_file": str(tmp_path / "state.json"),
        "brain_state_file": str(tmp_path / "run" / "brain_state.json"),
    }
    base.update(over)
    return BrainConfig(**{**BrainConfig().__dict__, **base})


def _brain(tmp_path, **cfg_over) -> Brain:
    return Brain(
        _cfg(tmp_path, **cfg_over),
        bridge=FakeBridge(),
        grabber=FakeGrabber(),
        localai=FakeLocalAI(),
        reflex_loop=FakeReflex(),
        deliberation_loop=FakeDeliberation(),
        task_queue=TaskQueue(),
        pending_action=PendingAction(),
    )


def _wait_until(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


# ===========================================================================
# atomic write and content
# ===========================================================================
def test_write_is_atomic_same_directory_and_leaves_no_temp_file(tmp_path, monkeypatch):
    target = tmp_path / "run" / "brain_state.json"
    seen = {}
    real_replace = os.replace

    def spy(src, dst):
        seen["src"] = src
        real_replace(src, dst)

    monkeypatch.setattr(live_state.os, "replace", spy)
    write_live_state(target, {"task": "find the ball"}, now=1000.0)
    assert Path(seen["src"]).parent == target.parent        # same dir: a rename
    assert list(target.parent.iterdir()) == [target]        # no temp file left
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o644   # the UI user can read it
    data = json.loads(target.read_text())
    assert data["version"] == SCHEMA_VERSION
    assert data["written_at"] == 1000.0
    assert data["task"] == "find the ball"


def test_failed_replace_keeps_the_old_file_and_removes_the_temp(tmp_path, monkeypatch):
    target = tmp_path / "brain_state.json"
    write_live_state(target, {"task": "old"}, now=1000.0)

    def boom(src, dst):
        raise OSError(5, "I/O error (injected)")

    monkeypatch.setattr(live_state.os, "replace", boom)
    with pytest.raises(OSError):
        write_live_state(target, {"task": "new"}, now=1001.0)
    assert json.loads(target.read_text())["task"] == "old"  # the reader never sees a partial file
    assert list(tmp_path.iterdir()) == [target]              # the temp file was removed


def test_snapshot_is_json_safe(tmp_path):
    class Mode(enum.Enum):
        HUMAN = "human"

    snap = {
        "when": dt.datetime(2026, 12, 4, 10, 0, tzinfo=dt.timezone.utc),
        "action": Action.model_validate({"intent": "stop", "cmd": "stop"}),
        "mode": Mode.HUMAN,
        "tags": {"b", "a"},
        "path": tmp_path,
        "bad_float": float("nan"),
        "inf": float("inf"),
        "nested": [(1, 2.5, None, True)],
    }
    target = tmp_path / "brain_state.json"
    write_live_state(target, snap, now=5.0)
    data = json.loads(target.read_text())   # strict JSON: no NaN literal
    assert data["when"] == "2026-12-04T10:00:00+00:00"
    assert data["action"]["cmd"] == "stop" and data["action"]["intent"] == "stop"
    assert data["mode"] == "human"
    assert data["tags"] == ["a", "b"]
    assert data["bad_float"] is None and data["inf"] is None
    assert data["nested"] == [[1, 2.5, None, True]]


def test_to_jsonable_never_raises_on_odd_objects():
    class Explodes:
        def __str__(self):
            raise RuntimeError("no str")

    assert to_jsonable(Explodes()) is None
    deep = {}
    node = deep
    for _ in range(100):
        node["x"] = {}
        node = node["x"]
    json.dumps(to_jsonable(deep), allow_nan=False)   # bounded depth, still valid JSON


# ===========================================================================
# secrets
# ===========================================================================
def test_credential_like_keys_are_excluded_from_the_file(tmp_path):
    snap = {
        "config": {"localai_api_key": "sk-SECRET-123", "vlm_model": "m1"},
        "headers": {"Authorization": "Bearer SECRET-BEARER"},
        "nested": [{"api_token": "SECRET-TOKEN"}, {"Password": "SECRET-PW"}],
        "task": "drive",
    }
    target = tmp_path / "brain_state.json"
    write_live_state(target, snap, now=5.0)
    text = target.read_text()
    for secret in ("sk-SECRET-123", "SECRET-BEARER", "SECRET-TOKEN", "SECRET-PW"):
        assert secret not in text
    for key in ("localai_api_key", "Authorization", "api_token", "Password"):
        assert key not in text
    data = json.loads(text)
    assert data["config"] == {"vlm_model": "m1"}             # other keys stay
    assert data["task"] == "drive"


def test_redact_drops_secret_keys_at_any_depth():
    assert redact({"a": {"b": {"localai_api_key": "x", "ok": 1}}}) == {"a": {"b": {"ok": 1}}}


def test_brain_state_file_never_contains_the_api_key(tmp_path):
    cfg = _cfg(tmp_path, localai_api_key="sk-BRAIN-SECRET-999")
    brain = Brain(cfg, bridge=FakeBridge(), grabber=FakeGrabber(), localai=FakeLocalAI(),
                  reflex_loop=FakeReflex(), deliberation_loop=FakeDeliberation(),
                  task_queue=TaskQueue(), pending_action=PendingAction())
    assert brain.write_state_now() is True
    text = Path(cfg.brain_state_file).read_text()
    assert "sk-BRAIN-SECRET-999" not in text
    assert "localai_api_key" not in text


# ===========================================================================
# the reader
# ===========================================================================
def _write_raw(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_reader_fresh_file_is_not_stale(tmp_path):
    p = tmp_path / "brain_state.json"
    write_live_state(p, {"task": "t"}, now=100.0)
    res = read_live_state(p, now=100.5)
    assert res["stale"] is False and res["reason"] == "ok"
    assert res["state"]["task"] == "t" and res["state"]["version"] == SCHEMA_VERSION
    assert res["age_s"] == pytest.approx(0.5)


def test_reader_missing_file_is_stale(tmp_path):
    res = read_live_state(tmp_path / "nope.json")
    assert res == {"stale": True, "reason": "missing", "age_s": None, "state": None}


def test_reader_old_file_is_stale(tmp_path):
    p = tmp_path / "brain_state.json"
    write_live_state(p, {"task": "t"}, now=100.0)
    res = read_live_state(p, now=100.0 + FRESH_MAX_AGE_S + 0.5)
    assert res["stale"] is True and res["reason"] == "old"
    assert res["state"] is None


@pytest.mark.parametrize("payload", [
    b"{not json",
    b"[1, 2, 3]",
    b'{"version": 1}',                               # no written_at
    b'{"version": 1, "written_at": "yesterday"}',
    b'{"version": 1, "written_at": true}',
    b'{"version": 1, "written_at": NaN}',
    b"\xff\xfe garbage",
])
def test_reader_malformed_file_is_stale(tmp_path, payload):
    p = tmp_path / "brain_state.json"
    _write_raw(p, payload)
    res = read_live_state(p, now=100.0)
    assert res["stale"] is True and res["reason"] == "malformed"
    assert res["state"] is None


def test_reader_other_schema_version_is_unsupported(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_raw(p, json.dumps({"version": SCHEMA_VERSION + 1, "written_at": 100.0}).encode())
    res = read_live_state(p, now=100.0)
    assert res["stale"] is True and res["reason"] == "unsupported"


def test_reader_oversized_file_is_rejected_unread(tmp_path):
    p = tmp_path / "brain_state.json"
    _write_raw(p, b" " * (live_state.MAX_FILE_BYTES + 10))
    assert read_live_state(p, now=100.0)["reason"] == "malformed"


# ===========================================================================
# the writer: rate limit, dirty flag, failures
# ===========================================================================
def _record_writes(monkeypatch):
    times = []
    real = brain_mod.write_live_state

    def counting(path, snapshot, **kw):
        times.append(time.monotonic())
        return real(path, snapshot, **kw)

    monkeypatch.setattr(brain_mod, "write_live_state", counting)
    return times


def test_writer_is_rate_limited_under_a_burst_of_changes(tmp_path, monkeypatch):
    times = _record_writes(monkeypatch)
    brain = _brain(tmp_path)
    brain.start()
    try:
        assert _wait_until(lambda: len(times) >= 1, timeout=3.0)
        for _ in range(40):                      # 40 changes within about 0.4 s
            brain._mark_state_dirty()
            time.sleep(0.01)
        time.sleep(1.2)
    finally:
        brain.stop()
    assert len(times) >= 2
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert min(gaps) >= brain_mod._STATE_WRITE_S - 0.05, gaps
    assert len(times) <= 6                       # a burst is not one write per change


def test_a_change_is_written_soon_not_at_the_heartbeat(tmp_path, monkeypatch):
    """The dirty flag writes at the next rate-limit slot (500 ms after the last
    write), not at the 1 s heartbeat. Without the flag the next write would be
    about 0.45 s after the change, so the 0.25 s bound below tells them apart."""
    times = _record_writes(monkeypatch)
    brain = _brain(tmp_path)
    brain.start()
    try:
        assert _wait_until(lambda: len(times) >= 1, timeout=3.0)
        time.sleep(0.05)
        anchor = times[-1]
        # Wait until the last write is 0.55 s old: the rate limit has passed,
        # and the heartbeat (1 s after that write) is still 0.45 s away.
        time.sleep(max(0.0, anchor + 0.55 - time.monotonic()))
        before = len(times)
        mark = time.monotonic()
        brain._mark_state_dirty()
        assert _wait_until(lambda: len(times) > before, timeout=1.0)
        delay = times[before] - mark
    finally:
        brain.stop()
    assert delay < 0.25, delay


def test_mode_change_marks_the_state_dirty(tmp_path):
    brain = _brain(tmp_path)
    assert not brain._state_dirty.is_set()
    brain._on_mode_change("human", None)
    assert brain._state_dirty.is_set()


def test_write_error_does_not_raise_and_is_logged_rate_limited(tmp_path, caplog):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")                      # a file where the directory should be
    brain = _brain(tmp_path, brain_state_file=str(blocker / "brain_state.json"))
    with caplog.at_level(logging.WARNING, logger="brain.brain"):
        results = [brain.write_state_now() for _ in range(5)]
    assert results == [False] * 5
    warnings = [r for r in caplog.records if "live state file" in r.getMessage()]
    assert len(warnings) == 1                    # one line, not five


def test_writer_thread_survives_write_errors(tmp_path, caplog):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    brain = _brain(tmp_path, brain_state_file=str(blocker / "brain_state.json"))
    with caplog.at_level(logging.WARNING, logger="brain.brain"):
        brain.start()
        try:
            assert _wait_until(lambda: brain._state_write_errors >= 2, timeout=4.0)
            assert brain._state_writer is not None and brain._state_writer.is_alive()
        finally:
            brain.stop()
    assert len([r for r in caplog.records if "live state file" in r.getMessage()]) == 1


def test_empty_brain_state_file_disables_the_writer(tmp_path, monkeypatch):
    times = _record_writes(monkeypatch)
    brain = _brain(tmp_path, brain_state_file="")
    brain.start()
    try:
        time.sleep(0.3)
        assert brain._state_writer is None
    finally:
        brain.stop()
    assert times == []


def test_stop_stops_the_writer_thread(tmp_path):
    brain = _brain(tmp_path)
    brain.start()
    writer = brain._state_writer
    assert writer is not None and writer.is_alive()
    brain.stop()
    assert not writer.is_alive()
    assert brain._state_writer is None


# ===========================================================================
# snapshot content
# ===========================================================================
def test_state_has_pending_action_with_age_and_last_vlm(tmp_path):
    decision = {"at": time.time(), "ok": True, "latency_s": 0.4,
                "action": {"intent": "find", "cmd": "drive", "speed": 20, "steer": 0},
                "reason": "the ball is ahead", "error": None}
    brain = Brain(_cfg(tmp_path), bridge=FakeBridge(), grabber=FakeGrabber(),
                  localai=FakeLocalAI(), reflex_loop=FakeReflex(),
                  deliberation_loop=FakeDeliberation(decision), task_queue=TaskQueue(),
                  pending_action=PendingAction())
    brain._pending.set({"intent": "find", "cmd": "drive", "speed": 20, "steer": 0})
    time.sleep(0.05)
    state = brain.state()
    assert state["pending_action"]["action"]["cmd"] == "drive"
    assert 0.0 <= state["pending_action"]["age_s"] < 5.0
    assert state["last_vlm"]["reason"] == "the ball is ahead"
    assert "health" in state and state["health"]["reflex_running"] is None  # fake: no property


def test_state_pending_is_none_when_the_slot_is_empty(tmp_path):
    brain = _brain(tmp_path)
    state = brain.state()
    assert state["pending_action"] is None
    assert state["last_vlm"] is None


def test_written_file_has_the_live_fields(tmp_path):
    brain = _brain(tmp_path)
    brain._pending.set({"intent": "stop", "cmd": "stop", "speed": 0, "steer": 0})
    assert brain.write_state_now() is True
    data = json.loads(Path(brain._cfg.brain_state_file).read_text())
    assert data["version"] == SCHEMA_VERSION
    assert isinstance(data["written_at"], float)
    for key in ("tank", "task", "pending_action", "last_vlm", "last_reflex",
                "last_deliberation", "modes", "health", "liveness", "config",
                "human_recording"):
        assert key in data, key
    assert data["pending_action"]["action"]["cmd"] == "stop"


def test_writer_reads_cached_modes_without_bridge_io(tmp_path):
    bridge = FakeBridge()
    brain = Brain(_cfg(tmp_path), bridge=bridge, grabber=FakeGrabber(), localai=FakeLocalAI(),
                  reflex_loop=FakeReflex(), deliberation_loop=FakeDeliberation(),
                  task_queue=TaskQueue(), pending_action=PendingAction())
    brain.write_state_now()
    assert bridge.state_reads == 0               # the file write did no bridge read
    brain.state()                                # the live view does read the bridge
    assert bridge.state_reads >= 1


# ===========================================================================
# the deliberation loop records its last decision
# ===========================================================================
def _deliberation(localai_reply, on_decision=None):
    pending = PendingAction()
    tasks = TaskQueue()
    tasks.set("find the ball")
    loop = DeliberationLoop(FakeGrabber(), FakeLocalAI(localai_reply), pending_action=pending,
                            task_queue=tasks, on_decision=on_decision)
    return loop, pending


def test_last_decision_records_a_valid_action(tmp_path):
    calls = []
    raw = json.dumps({"intent": "find", "cmd": "drive", "speed": 30, "steer": 5,
                      "reason": "the ball is to the left"})
    loop, pending = _deliberation({"ok": True, "raw": raw}, on_decision=lambda: calls.append(1))
    assert loop.last_decision is None
    loop._tick()
    d = loop.last_decision
    assert d["ok"] is True and d["error"] is None
    assert d["action"]["cmd"] == "drive" and d["action"]["speed"] == 30
    assert d["reason"] == "the ball is to the left"
    assert d["latency_s"] >= 0.0 and d["at"] > 0
    assert calls == [1]                          # the brain is told a decision was made
    assert pending.get()["speed"] == 30


def test_last_decision_records_a_vlm_failure(tmp_path):
    loop, pending = _deliberation({"ok": False, "error": "timeout after 60 s"})
    loop._tick()
    d = loop.last_decision
    assert d["ok"] is False and d["action"] is None
    assert d["error"].startswith("VLM call failed")
    assert pending.get() is None


def test_last_decision_records_a_malformed_reply(tmp_path):
    loop, _ = _deliberation({"ok": True, "raw": "this is not json"})
    loop._tick()
    d = loop.last_decision
    assert d["ok"] is False and d["error"] == "malformed VLM reply"


def test_a_failing_on_decision_hook_does_not_break_the_loop(tmp_path):
    def boom():
        raise RuntimeError("hook failed")

    raw = json.dumps({"intent": "stop", "cmd": "stop"})
    loop, _ = _deliberation({"ok": True, "raw": raw}, on_decision=boom)
    loop._tick()                                 # must not raise
    assert loop.last_decision["ok"] is True


def test_last_decision_is_a_copy(tmp_path):
    raw = json.dumps({"intent": "stop", "cmd": "stop"})
    loop, _ = _deliberation({"ok": True, "raw": raw})
    loop._tick()
    loop.last_decision["ok"] = "tampered"
    assert loop.last_decision["ok"] is True


def test_reflex_and_deliberation_report_not_running_before_start(tmp_path):
    from brain.reflex import ReflexLoop
    from brain.control_modes import ControlModeMonitor

    loop, _ = _deliberation({"ok": True, "raw": "{}"})
    assert loop.running is False
    reflex = ReflexLoop(FakeGrabber(), FakeLocalAI(), _controller_stub(), FakeBridge(),
                        pending_action=lambda: None, hz=10,
                        modes=ControlModeMonitor(FakeBridge(), poll_s=0.0))
    assert reflex.running is False and reflex.last_tick_at is None


def _controller_stub():
    from brain.reflex import ReflexController
    return ReflexController(enabled=False)


# ===========================================================================
# config key
# ===========================================================================
def test_brain_state_file_default_and_shipped_yaml():
    assert BrainConfig().brain_state_file == "/run/tankie/brain_state.json"
    shipped = Path(__file__).resolve().parents[2] / "raspberry_pi" / "conf" / "brain.yaml"
    assert "brain_state_file: /run/tankie/brain_state.json" in shipped.read_text()


def test_brain_state_file_from_yaml_and_env(tmp_path):
    yaml_path = tmp_path / "brain.yaml"
    yaml_path.write_text("brain_state_file: /run/yaml/state.json\n")
    assert load_config(yaml_path, env={}).brain_state_file == "/run/yaml/state.json"
    cfg = load_config(yaml_path, env={"TANKIE_BRAIN_STATE_FILE": "/run/env/state.json"})
    assert cfg.brain_state_file == "/run/env/state.json"


@pytest.mark.parametrize("value", ["relative/state.json", "", "   ", 42, ["/run/x"]])
def test_brain_state_file_invalid_falls_back_to_default(tmp_path, value, caplog):
    import yaml as _yaml

    yaml_path = tmp_path / "brain.yaml"
    yaml_path.write_text(_yaml.safe_dump({"brain_state_file": value}))
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        cfg = load_config(yaml_path, env={})
    assert cfg.brain_state_file == "/run/tankie/brain_state.json"
    assert any("brain_state_file" in r.getMessage() for r in caplog.records)


def test_brain_state_file_env_relative_falls_back(tmp_path):
    cfg = load_config(tmp_path / "missing.yaml", env={"TANKIE_BRAIN_STATE_FILE": "rel.json"})
    assert cfg.brain_state_file == "/run/tankie/brain_state.json"


def test_brain_state_file_is_in_the_config_summary(tmp_path):
    brain = _brain(tmp_path)
    assert brain.state()["config"]["brain_state_file"] == brain._cfg.brain_state_file
