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
    # A frame frozen 2.5 s: older than the guard, but still delivered by FrameGrab.
    grabber = _FrozenGrabber(frozen_age=2.5, stale_after_s=cfg.grab_stale_after_s)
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
    y.write_text("deliberate_max_frame_age_s: 2.0\ngrab_stale_after_s: 3.0\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        load_config(path=y, env={})
    assert not any("can never trigger" in r.getMessage() for r in caplog.records)


def test_shipped_brain_yaml_has_the_new_defaults_and_no_frame_age_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(env={})   # the repo's conf/brain.yaml
    assert c.pending_drive_ttl_s == 2.0
    assert c.deliberate_max_frame_age_s == 2.0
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
