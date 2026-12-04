"""Issue #140: pending drive actions expire, a camera dropout clears the slot,
and the frame-age guard is reachable with the shipped defaults.

Everything here is deterministic: the pending slot and the reflex loop take an
injected fake clock, and the loops are driven with ``_tick()`` (no threads).
"""

from __future__ import annotations

import logging

import numpy as np
import pytest

from brain.config import BrainConfig, load_config
from brain.deliberate import DeliberationLoop
from brain.pending_action import PendingAction
from brain.reflex import IDLE_CMD, ReflexController, ReflexLoop

IMG_W, IMG_H = 640, 480
DRIVE_40 = {"cmd": "drive", "speed": 40, "steer": 0, "reason": "fwd"}


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeGrabber:
    def __init__(self, frame=None):
        self.frame = frame

    def read_latest(self):
        return self.frame


class FakeLocalAI:
    def detect(self, image_b64, min_confidence=0.5):
        return {"ok": True, "detections": []}


class FakeBridge:
    def __init__(self):
        self.sent = []

    def send(self, cmd):
        self.sent.append(cmd)
        return {"ok": True}


def _frame():
    return np.zeros((IMG_H, IMG_W, 3), dtype=np.uint8)


def _loop(slot, clock, bridge, grabber=None, ttl=2.0):
    controller = ReflexController(enabled=False)
    return ReflexLoop(
        grabber if grabber is not None else FakeGrabber(_frame()),
        FakeLocalAI(), controller, bridge,
        pending_action=slot.get, pending_clear=slot.clear,
        pending_snapshot=slot.snapshot, pending_ttl_s=ttl, clock=clock, hz=100,
    )


# ===========================================================================
# PendingAction: the clock, age and atomic snapshot
# ===========================================================================

def test_slot_records_set_time_on_the_injected_clock():
    clock = FakeClock(50.0)
    slot = PendingAction(clock=clock)
    slot.set(DRIVE_40)
    assert slot.set_time() == 50.0
    clock.advance(1.5)
    assert slot.age_s() == pytest.approx(1.5)


def test_every_set_refreshes_the_time():
    clock = FakeClock(0.0)
    slot = PendingAction(clock=clock)
    slot.set(DRIVE_40)
    clock.advance(5.0)
    slot.set(DRIVE_40)  # a newer proposal restarts the age
    assert slot.age_s() == pytest.approx(0.0)


def test_age_and_time_are_none_when_empty_and_after_clear():
    slot = PendingAction(clock=FakeClock())
    assert slot.age_s() is None and slot.set_time() is None
    slot.set(DRIVE_40)
    slot.clear()
    assert slot.age_s() is None and slot.set_time() is None
    assert slot.snapshot() == (None, None)


def test_snapshot_returns_a_copy_and_its_age_together():
    clock = FakeClock(0.0)
    slot = PendingAction(clock=clock)
    slot.set(DRIVE_40)
    clock.advance(3.0)
    action, age = slot.snapshot()
    assert action == DRIVE_40 and age == pytest.approx(3.0)
    action["speed"] = 99                       # the caller's copy
    assert slot.get()["speed"] == 40


def test_default_clock_is_monotonic_not_wall_time():
    import time as time_mod
    slot = PendingAction()
    slot.set(DRIVE_40)
    assert abs(slot.set_time() - time_mod.monotonic()) < 5.0


# ===========================================================================
# Reflex loop: the drive TTL
# ===========================================================================

def test_drive_older_than_ttl_is_expired_and_the_tank_idles():
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    slot.set(DRIVE_40)
    clock.advance(2.5)                         # > 2.0 s TTL
    loop = _loop(slot, clock, bridge)
    loop._tick()
    assert bridge.sent == [IDLE_CMD]           # no drive: idle (drive 0 0)
    assert slot.get() is None                  # slot cleared
    assert loop.last_result["reason"] == "idle"


def test_fresh_drive_passes_through():
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    slot.set(DRIVE_40)
    clock.advance(1.0)                         # < TTL
    _loop(slot, clock, bridge)._tick()
    assert bridge.sent == [{"cmd": "drive", "speed": 40, "steer": 0}]
    assert slot.get() == DRIVE_40              # still in force


def test_drive_exactly_at_the_ttl_still_passes():
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    slot.set(DRIVE_40)
    clock.advance(2.0)                         # expiry is strictly "older than"
    _loop(slot, clock, bridge)._tick()
    assert bridge.sent == [{"cmd": "drive", "speed": 40, "steer": 0}]


def test_expired_drive_stays_expired_until_a_new_decision():
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    slot.set(DRIVE_40)
    clock.advance(10.0)
    loop = _loop(slot, clock, bridge)
    for _ in range(3):
        loop._tick()
    assert bridge.sent == [IDLE_CMD, IDLE_CMD, IDLE_CMD]
    slot.set(dict(DRIVE_40, speed=20))         # a fresh VLM decision
    loop._tick()
    assert bridge.sent[-1] == {"cmd": "drive", "speed": 20, "steer": 0}


def test_expiry_is_logged_once_per_rate_window(caplog):
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    loop = _loop(slot, clock, bridge)
    def expired_lines():
        return [r for r in caplog.records if "expired" in r.getMessage()]

    with caplog.at_level(logging.INFO, logger="brain.reflex"):
        for _ in range(3):                     # expiries 2.2 s apart: 4.4 s in all
            slot.set(DRIVE_40)
            clock.advance(2.1)                 # age 2.1 s > 2.0 s TTL
            loop._tick()
            clock.advance(0.1)
        assert len(expired_lines()) == 1
        assert expired_lines()[0].levelno == logging.INFO
        clock.advance(10.0)                    # outside the window: logged again
        slot.set(DRIVE_40)
        clock.advance(2.1)
        loop._tick()
        assert len(expired_lines()) == 2


def test_pan_and_tilt_are_one_shot_and_never_expire():
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    slot.set({"cmd": "pan", "pan": 90, "tilt": None, "reason": "look"})
    clock.advance(60.0)                        # far past the drive TTL
    _loop(slot, clock, bridge)._tick()
    assert bridge.sent == [{"cmd": "pan", "angle": 90}]  # applied, not expired
    assert slot.get() is None                  # consumed once (#101)


def test_ttl_is_not_applied_without_a_snapshot():
    """Unit-test fakes with only get/clear have no age, so no TTL (documented)."""
    bridge = FakeBridge()
    value = dict(DRIVE_40)
    loop = ReflexLoop(FakeGrabber(_frame()), FakeLocalAI(), ReflexController(),
                      bridge, pending_action=lambda: value, hz=100)
    loop._tick()
    loop._tick()
    assert bridge.sent == [{"cmd": "drive", "speed": 40, "steer": 0}] * 2


def test_default_ttl_matches_the_config_default():
    from brain.reflex import DEFAULT_PENDING_TTL_S
    assert DEFAULT_PENDING_TTL_S == BrainConfig().pending_drive_ttl_s


# ===========================================================================
# Camera dropout: the slot is cleared, nothing resumes when frames return
# ===========================================================================

def test_reflex_no_frame_clears_the_pending_drive_and_idles():
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    slot.set(DRIVE_40)                         # fresh: would pass through otherwise
    _loop(slot, clock, bridge, grabber=FakeGrabber(None))._tick()
    assert bridge.sent == [IDLE_CMD]
    assert slot.get() is None


def test_no_stale_drive_is_sent_when_frames_return_after_a_dropout():
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    bridge = FakeBridge()
    grabber = FakeGrabber(_frame())
    slot.set(DRIVE_40)
    loop = _loop(slot, clock, bridge, grabber=grabber)
    loop._tick()                               # drive from before the outage
    grabber.frame = None                       # camera drops out
    loop._tick()
    clock.advance(0.5)                         # still within the TTL
    grabber.frame = _frame()                   # frames come back
    loop._tick()
    loop._tick()
    assert bridge.sent == [{"cmd": "drive", "speed": 40, "steer": 0},
                           IDLE_CMD, IDLE_CMD, IDLE_CMD]
    assert slot.get() is None


# ===========================================================================
# The frame-age guard is reachable with the shipped defaults (#140 option a)
# ===========================================================================

class _FrozenGrabber:
    """Frozen stream as FrameGrab reports it: delivers until ``stale_after_s``."""

    def __init__(self, frozen_age, stale_after_s):
        self.frozen_age = frozen_age
        self.stale_after_s = stale_after_s
        self.frames = [_frame()]

    def frozen_s(self):
        return self.frozen_age

    def age_s(self):
        return 0.0

    def read_sequence(self, n=4):
        return list(self.frames) if self.frozen_age <= self.stale_after_s else []

    def read_latest(self):
        return self.frames[-1] if self.frozen_age <= self.stale_after_s else None


class _Tasks:
    def current(self):
        return "go to the flag"


class _Chat:
    def __init__(self):
        self.calls = 0

    def chat(self, messages, images_b64=None, task=""):
        self.calls += 1
        return {"ok": True, "raw": "{}"}


def test_frame_age_guard_triggers_with_the_shipped_defaults():
    cfg = BrainConfig()
    # A frame frozen 2.8 s: older than the guard (2.5 s), but still delivered by FrameGrab.
    grabber = _FrozenGrabber(frozen_age=2.8, stale_after_s=cfg.grab_stale_after_s)
    chat = _Chat()
    slot = PendingAction(clock=FakeClock())
    slot.set(DRIVE_40)
    loop = DeliberationLoop(grabber, chat, slot, _Tasks(),
                            max_frame_age_s=cfg.deliberate_max_frame_age_s)
    loop._tick()
    assert chat.calls == 0                     # no VLM call on a frozen view
    assert slot.get() is None                  # and the stale drive is cleared


def test_shipped_frame_age_threshold_is_below_the_stale_threshold():
    cfg = BrainConfig()
    assert cfg.deliberate_max_frame_age_s < cfg.grab_stale_after_s


def test_deliberation_clears_pending_when_the_camera_is_stale():
    """Past the stale threshold FrameGrab returns no frames; the slot is cleared."""
    cfg = BrainConfig()
    grabber = _FrozenGrabber(frozen_age=cfg.grab_stale_after_s + 5.0,
                             stale_after_s=cfg.grab_stale_after_s)
    chat = _Chat()
    slot = PendingAction(clock=FakeClock())
    slot.set(DRIVE_40)
    loop = DeliberationLoop(grabber, chat, slot, _Tasks(),
                            max_frame_age_s=cfg.deliberate_max_frame_age_s)
    loop._tick()
    assert chat.calls == 0
    assert slot.get() is None


# ===========================================================================
# Config: pending_drive_ttl_s, its validation, and the frame-age warning
# ===========================================================================

def test_config_pending_drive_ttl_default_is_2_seconds():
    assert BrainConfig().pending_drive_ttl_s == 2.0


def test_config_pending_drive_ttl_from_yaml(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("pending_drive_ttl_s: 1.5\n")
    assert load_config(path=y, env={}).pending_drive_ttl_s == 1.5


def test_config_pending_drive_ttl_from_env_overrides_yaml(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("pending_drive_ttl_s: 1.5\n")
    c = load_config(path=y, env={"TANKIE_PENDING_DRIVE_TTL_S": "4"})
    assert c.pending_drive_ttl_s == 4.0


@pytest.mark.parametrize("bad", ["0", "-1", "31", "abc", "nan", "inf", "true"])
def test_config_pending_drive_ttl_invalid_env_falls_back_with_a_warning(tmp_path, caplog, bad):
    y = tmp_path / "brain.yaml"
    y.write_text("")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(path=y, env={"TANKIE_PENDING_DRIVE_TTL_S": bad})
    assert c.pending_drive_ttl_s == 2.0
    assert any("pending_drive_ttl_s" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("bad", ["0", "-1", "31", ".nan", ".inf", "true"])
def test_config_pending_drive_ttl_invalid_yaml_falls_back_with_a_warning(tmp_path, caplog, bad):
    y = tmp_path / "brain.yaml"
    y.write_text(f"pending_drive_ttl_s: {bad}\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(path=y, env={})
    assert c.pending_drive_ttl_s == 2.0
    assert any("pending_drive_ttl_s" in r.getMessage() for r in caplog.records)


def test_config_pending_drive_ttl_upper_bound_is_accepted(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("pending_drive_ttl_s: 30\n")
    assert load_config(path=y, env={}).pending_drive_ttl_s == 30.0


def test_frame_age_warning_when_the_guard_is_unreachable(tmp_path, caplog):
    y = tmp_path / "brain.yaml"
    y.write_text("deliberate_max_frame_age_s: 5.0\ngrab_stale_after_s: 3.0\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        load_config(path=y, env={})
    assert any("can never trigger" in r.getMessage() for r in caplog.records)


def test_frame_age_warning_when_equal_to_the_stale_threshold(tmp_path, caplog):
    y = tmp_path / "brain.yaml"
    y.write_text("deliberate_max_frame_age_s: 3.0\ngrab_stale_after_s: 3.0\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(path=y, env={})
    assert c.deliberate_max_frame_age_s == 3.0  # kept as set; only warned
    assert any("can never trigger" in r.getMessage() for r in caplog.records)


def test_no_frame_age_warning_with_the_shipped_values(tmp_path, caplog):
    y = tmp_path / "brain.yaml"
    y.write_text("deliberate_max_frame_age_s: 2.5\ngrab_stale_after_s: 3.0\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        load_config(path=y, env={})
    assert not any("can never trigger" in r.getMessage() for r in caplog.records)


def test_shipped_brain_yaml_has_the_new_defaults_and_no_frame_age_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(env={})   # the repo's conf/brain.yaml
    assert c.pending_drive_ttl_s == 2.0
    assert c.deliberate_max_frame_age_s == 2.5
    assert not any("can never trigger" in r.getMessage() for r in caplog.records)


# ===========================================================================
# Live state (#210): the pending action and its age are still shown
# ===========================================================================

def test_live_state_shows_pending_action_and_its_age(tmp_path):
    from brain.brain import Brain
    from brain.task_queue import TaskQueue
    from test_live_state import (FakeBridge as LBridge, FakeDeliberation, FakeGrabber as LGrab,
                                 FakeLocalAI as LLocal, FakeReflex, _cfg)
    clock = FakeClock()
    slot = PendingAction(clock=clock)
    brain = Brain(_cfg(tmp_path), bridge=LBridge(), grabber=LGrab(), localai=LLocal(),
                  reflex_loop=FakeReflex(), deliberation_loop=FakeDeliberation(None),
                  task_queue=TaskQueue(), pending_action=slot)
    slot.set(DRIVE_40)
    clock.advance(1.5)
    state = brain.state()
    assert state["pending_action"]["action"]["cmd"] == "drive"
    assert state["pending_action"]["age_s"] == pytest.approx(1.5)
    assert state["config"]["pending_drive_ttl_s"] == 2.0


# ===========================================================================
# Decision age (#140 fix 1): a late VLM answer is dropped, not driven on
# ===========================================================================

class _SlowChat:
    """A VLM stand-in that takes ``latency`` seconds on the fake clock."""

    def __init__(self, clock, latency, raw):
        self._clock = clock
        self._latency = latency
        self._raw = raw
        self.calls = 0

    def chat(self, messages, images_b64=None, task=""):
        self.calls += 1
        self._clock.advance(self._latency)
        return {"ok": True, "raw": self._raw}


class _NoAgeGrabber:
    """A grabber without frozen-detection: the frame age is unknown."""

    def __init__(self):
        self.frames = [_frame()]

    def read_sequence(self, n=4):
        return list(self.frames)

    def read_latest(self):
        return self.frames[-1]


DRIVE_RAW = ('{"intent": "find", "cmd": "drive", "speed": 30, "steer": 0, '
             '"pan": null, "tilt": null, "say": "", "reason": "fwd"}')
PAN_RAW = ('{"intent": "find", "cmd": "pan", "speed": 0, "steer": 0, '
           '"pan": 45, "tilt": null, "say": "", "reason": "look"}')


def _decision_loop(clock, *, latency, raw=DRIVE_RAW, grabber=None, max_age=15.0):
    slot = PendingAction(clock=clock)
    slot.set(DRIVE_40)                         # an older drive still in the slot
    chat = _SlowChat(clock, latency, raw)
    loop = DeliberationLoop(
        grabber if grabber is not None else _FrozenGrabber(frozen_age=2.0, stale_after_s=3.0),
        chat, slot, _Tasks(), max_frame_age_s=2.5, max_decision_age_s=max_age,
        clock=clock)
    return loop, slot, chat


def test_decision_over_the_limit_is_dropped_and_the_slot_cleared():
    """latency 14 s + frames 2 s old = 16 s > 15 s: the answer is not used."""
    clock = FakeClock()
    loop, slot, chat = _decision_loop(clock, latency=14.0)
    loop._tick()
    assert chat.calls == 1                     # the VLM was called...
    assert slot.get() is None                  # ...but its late drive never lands
    d = loop.last_decision
    assert d["ok"] is False
    assert d["action"] is None
    assert d["error"] == "decision too old (16.0 s)"
    assert loop.valid_actions == 0


def test_decision_just_under_the_limit_is_kept():
    """latency 12 s + frames 2 s old = 14 s < 15 s: a normal answer is kept."""
    clock = FakeClock()
    loop, slot, _ = _decision_loop(clock, latency=12.0)
    loop._tick()
    assert slot.get()["cmd"] == "drive"
    assert slot.get()["speed"] == 30           # the new decision, not DRIVE_40
    assert loop.last_decision["ok"] is True


def test_decision_exactly_at_the_limit_is_kept():
    """Expiry is strictly 'older than': 13 + 2 = 15 s is still kept."""
    clock = FakeClock()
    loop, slot, _ = _decision_loop(clock, latency=13.0)
    loop._tick()
    assert slot.get()["speed"] == 30


def test_frame_age_counts_toward_the_limit_not_only_latency():
    """Latency alone (14.9 s) is under 15 s; with 2 s of frame age it is not."""
    clock = FakeClock()
    loop, slot, _ = _decision_loop(clock, latency=14.9)
    loop._tick()
    assert slot.get() is None


def test_missing_frame_age_uses_latency_alone():
    clock = FakeClock()
    kept, slot_kept, _ = _decision_loop(clock, latency=14.9, grabber=_NoAgeGrabber())
    kept._tick()
    assert slot_kept.get()["speed"] == 30
    dropped, slot_dropped, _ = _decision_loop(FakeClock(), latency=15.1,
                                              grabber=_NoAgeGrabber())
    dropped._tick()
    assert slot_dropped.get() is None
    assert dropped.last_decision["error"] == "decision too old (15.1 s)"


def test_a_late_pan_is_dropped_too():
    clock = FakeClock()
    loop, slot, _ = _decision_loop(clock, latency=14.0, raw=PAN_RAW)
    loop._tick()
    assert slot.get() is None
    assert loop.last_decision["ok"] is False


def test_too_old_decision_drop_is_logged_once_per_window(caplog):
    """Two drops in the same window log once; a drop after the window logs again.

    The drops are driven through _drop_stale_decision with the clock held still:
    a real VLM call advances the clock by its own latency, so two real drops are
    never close together in time.
    """
    clock = FakeClock()
    loop, slot, _ = _decision_loop(clock, latency=14.0)
    with caplog.at_level(logging.INFO, logger="brain.deliberate"):
        loop._drop_stale_decision(latency_s=14.0, decision_age_s=16.0)
        loop._drop_stale_decision(latency_s=14.0, decision_age_s=16.0)  # same instant
        assert len([r for r in caplog.records if "too old" in r.getMessage()]) == 1
        clock.advance(10.0)
        loop._drop_stale_decision(latency_s=14.0, decision_age_s=16.0)
        assert len([r for r in caplog.records if "too old" in r.getMessage()]) == 2
    assert slot.get() is None


# --- config: deliberate_max_decision_age_s -----------------------------------

def test_config_decision_age_default_and_shipped_value():
    assert BrainConfig().deliberate_max_decision_age_s == 15.0
    assert load_config(env={}).deliberate_max_decision_age_s == 15.0


def test_config_decision_age_from_yaml_and_env(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("deliberate_max_decision_age_s: 20\n")
    assert load_config(path=y, env={}).deliberate_max_decision_age_s == 20.0
    assert load_config(path=y, env={"TANKIE_DELIBERATE_MAX_DECISION_AGE_S": "9"}
                       ).deliberate_max_decision_age_s == 9.0


def test_config_decision_age_upper_bound_is_accepted(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("deliberate_max_decision_age_s: 120\n")
    assert load_config(path=y, env={}).deliberate_max_decision_age_s == 120.0


@pytest.mark.parametrize("bad", ["0", "-3", "121", "abc", "nan", "inf", "true"])
def test_config_decision_age_invalid_env_falls_back_with_a_warning(tmp_path, caplog, bad):
    y = tmp_path / "brain.yaml"
    y.write_text("")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(path=y, env={"TANKIE_DELIBERATE_MAX_DECISION_AGE_S": bad})
    assert c.deliberate_max_decision_age_s == 15.0
    assert any("deliberate_max_decision_age_s" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("bad", ["0", "-3", "121", ".nan", "true"])
def test_config_decision_age_invalid_yaml_falls_back_with_a_warning(tmp_path, caplog, bad):
    y = tmp_path / "brain.yaml"
    y.write_text(f"deliberate_max_decision_age_s: {bad}\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(path=y, env={})
    assert c.deliberate_max_decision_age_s == 15.0
    assert any("deliberate_max_decision_age_s" in r.getMessage() for r in caplog.records)


# ===========================================================================
# Fix 3: the TTL is wired by Brain, and a missing snapshot is loud
# ===========================================================================

def test_brain_wires_the_pending_ttl_into_the_reflex_loop(tmp_path):
    from brain.brain import Brain
    from brain.task_queue import TaskQueue
    from test_live_state import FakeBridge as LBridge
    from test_live_state import FakeDeliberation
    from test_live_state import FakeGrabber as LGrab
    from test_live_state import FakeLocalAI as LLocal
    from test_live_state import _cfg

    clock = FakeClock()
    slot = PendingAction(clock=clock)
    cfg = _cfg(tmp_path, pending_drive_ttl_s=3.5)
    brain = Brain(cfg, bridge=LBridge(), grabber=LGrab(), localai=LLocal(),
                  deliberation_loop=FakeDeliberation(None), task_queue=TaskQueue(),
                  pending_action=slot)
    reflex = brain._reflex
    assert reflex is not None
    assert reflex._pending_snapshot is not None      # the age is available
    assert reflex._pending_ttl_s == 3.5              # and it is the configured TTL
    # the wiring is live: a drive older than 3.5 s is expired by the reflex loop
    slot.set(DRIVE_40)
    clock.advance(3.6)
    assert reflex._pending_fresh() is None
    assert slot.get() is None


def test_brain_wires_the_decision_age_into_the_deliberation_loop(tmp_path):
    from brain.brain import Brain
    from brain.task_queue import TaskQueue
    from test_live_state import FakeBridge as LBridge
    from test_live_state import FakeGrabber as LGrab
    from test_live_state import FakeLocalAI as LLocal
    from test_live_state import _cfg

    # no deliberation_loop fake: the real loop must be built from the config
    brain = Brain(_cfg(tmp_path, deliberate_max_decision_age_s=11.0),
                  bridge=LBridge(), grabber=LGrab(), localai=LLocal(),
                  task_queue=TaskQueue(), pending_action=PendingAction())
    assert brain._deliberation is not None
    assert brain._deliberation._max_decision_age_s == 11.0


def test_reflex_warns_when_a_pending_source_has_no_snapshot(caplog):
    with caplog.at_level(logging.WARNING, logger="brain.reflex"):
        ReflexLoop(FakeGrabber(_frame()), FakeLocalAI(), ReflexController(), FakeBridge(),
                   pending_action=lambda: None, hz=100)
    assert any("NOT enforced" in r.getMessage() for r in caplog.records)


def test_reflex_does_not_warn_when_the_snapshot_is_given(caplog):
    from brain.pending_action import PendingAction as PA
    slot = PA(clock=FakeClock())
    with caplog.at_level(logging.WARNING, logger="brain.reflex"):
        ReflexLoop(FakeGrabber(_frame()), FakeLocalAI(), ReflexController(), FakeBridge(),
                   pending_action=slot.get, pending_snapshot=slot.snapshot, hz=100)
    assert not any("NOT enforced" in r.getMessage() for r in caplog.records)


def test_reflex_does_not_warn_without_any_pending_source(caplog):
    with caplog.at_level(logging.WARNING, logger="brain.reflex"):
        ReflexLoop(FakeGrabber(_frame()), FakeLocalAI(), ReflexController(), FakeBridge(),
                   hz=100)
    assert not any("NOT enforced" in r.getMessage() for r in caplog.records)
