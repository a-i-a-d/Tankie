"""Offline tests for the bridge control modes as the brain uses them (issue #195).

Run from the repo root:  ``pytest tests/brain/ -q``

The bridge decides who may drive and aim the camera (issue #193). These tests
prove the brain's side of it, with fakes only (no bridge, no tank, no VLM):

  * drive ``human`` or unknown => the reflex loop sends nothing and the
    deliberation loop makes no VLM call; the pending action is cleared;
  * the ai -> human switch cancels (default) or pauses the task
    (``human_mode_task``); returning to ai never resumes a stale pending action;
  * camera ``human`` while drive is ``ai`` => drive goes on, no pan/tilt, and the
    prompt says the model does not control the camera and gives pan/tilt;
  * a ``code: mode`` reply from the bridge is quiet and pauses until the next read;
  * the ``human_mode_task`` config key (default, env, invalid value);
  * the modes show in ``Brain.state()`` and in ``brain_cli state``.
"""

from __future__ import annotations

import json
import logging

import numpy as np
import pytest

from brain.brain import Brain, read_task_file
from brain.brain_cli import build_state, cmd_state
from brain.config import BrainConfig, default_config_path, load_config
from brain.control_modes import ControlModeMonitor, parse_control_state
from brain.deliberate import DeliberationLoop, build_vlm_prompt
from brain.pending_action import PendingAction
from brain.reflex import IDLE_CMD, ReflexController, ReflexLoop
from brain.task_queue import TaskQueue


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
def state_reply(drive="ai", camera="ai", *, maintenance=False, pan=None, tilt=None):
    """The bridge's ``state`` reply shape (no ``ok`` key on success)."""
    return {
        "link_up": True,
        "maintenance": maintenance,
        "control": {"drive": drive, "camera": camera},
        "last_state": {"pan": pan, "tilt": tilt},
    }


class FakeStateBridge:
    """Answers ``state`` from ``self.state`` and records every other command.

    ``events`` keeps the order of ``state`` reads and sends, so a test can
    check what happened between two ticks.
    """

    def __init__(self, state=None):
        self.state = state
        self.drive_reply = {"ok": True}
        self.raise_on_state = None
        self.sent = []
        self.state_reads = 0
        self.events = []

    def send(self, cmd):
        if cmd.get("cmd") == "state":
            self.events.append("state")
            self.state_reads += 1
            if self.raise_on_state is not None:
                raise self.raise_on_state
            return self.state
        self.events.append(f"send:{cmd.get('cmd')}")
        self.sent.append(dict(cmd))
        return self.drive_reply


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeGrabber:
    def __init__(self, frames=None):
        self.frames = frames if frames is not None else [b"\xff\xd8jpeg"]
        self.calls = 0

    def read_latest(self):
        self.calls += 1
        return np.zeros((4, 4, 3), dtype=np.uint8)

    def read_sequence(self, n=4):
        self.calls += 1
        return list(self.frames)


class FakeLocalAI:
    """``detect()`` finds nothing; ``chat()`` returns a fixed result and records calls."""

    def __init__(self, raw=None, on_chat=None):
        self.raw = raw
        self.on_chat = on_chat
        self.chat_calls = []

    def detect(self, image_b64, min_confidence=0.5):
        return {"ok": True, "detections": []}

    def chat(self, messages, images_b64=None, task=""):
        self.chat_calls.append({"messages": messages, "task": task})
        if self.on_chat is not None:
            self.on_chat()
        return {"ok": True, "raw": self.raw if self.raw is not None else _action_json()}


def _action_json(**over) -> str:
    base = {"intent": "go_to", "cmd": "drive", "speed": 40, "steer": 0,
            "pan": None, "tilt": None, "say": "", "reason": "heading to goal"}
    base.update(over)
    return json.dumps(base)


class _Pending:
    """A pending-action slot with get/clear, like PendingAction."""

    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def clear(self):
        self.value = None


def _monitor(bridge, clock=None, on_change=None, poll_s=0.25):
    return ControlModeMonitor(bridge, poll_s=poll_s, on_change=on_change,
                              clock=clock or Clock())


def _reflex(bridge, modes, pending=None):
    pending = pending if pending is not None else _Pending()
    loop = ReflexLoop(
        FakeGrabber(), FakeLocalAI(), ReflexController(enabled=False), bridge,
        pending_action=pending.get, pending_clear=pending.clear, hz=100, modes=modes,
    )
    return loop, pending


DRIVE_40 = {"cmd": "drive", "speed": 40, "steer": 0}
PAN_90 = {"cmd": "pan", "pan": 90, "tilt": None, "reason": "look"}


# ===========================================================================
# parsing the bridge state reply (pure)
# ===========================================================================
def test_parse_ai_drive_is_drivable():
    snap = parse_control_state(state_reply("ai", "ai", pan=40, tilt=70))
    assert snap.readable and snap.drive == "ai" and snap.camera == "ai"
    assert snap.drive_ai and snap.camera_ai
    assert (snap.pan, snap.tilt) == (40, 70)
    assert snap.paused_reason is None


def test_parse_human_drive_is_paused_with_reason():
    snap = parse_control_state(state_reply("human", "ai"))
    assert not snap.drive_ai
    assert snap.drive_human
    assert "human" in snap.paused_reason


@pytest.mark.parametrize("reply", [
    None,
    "not a dict",
    {},
    {"control": None},
    {"control": "ai"},
    {"control": {}},
    {"control": {"drive": "turbo"}},
    {"control": {"drive": None}},
])
def test_parse_unknown_drive_is_unreadable_and_paused(reply):
    snap = parse_control_state(reply)
    assert not snap.readable
    assert snap.drive is None
    assert not snap.drive_ai
    assert snap.paused_reason


def test_parse_error_reply_is_paused():
    snap = parse_control_state({"ok": False, "error": "bridge timeout after 1.0s"})
    assert not snap.readable and not snap.drive_ai
    assert "timeout" in snap.paused_reason


def test_parse_missing_or_unknown_camera_is_not_camera_ai():
    snap = parse_control_state({"control": {"drive": "ai"}})
    assert snap.drive_ai and snap.camera is None and not snap.camera_ai
    snap2 = parse_control_state({"control": {"drive": "ai", "camera": "robot"}})
    assert snap2.camera is None and not snap2.camera_ai


def test_parse_pan_tilt_ignores_bools_and_missing_values():
    snap = parse_control_state({"control": {"drive": "ai", "camera": "ai"},
                                "last_state": {"pan": True, "tilt": None}})
    assert snap.pan is None and snap.tilt is None
    snap2 = parse_control_state({"control": {"drive": "ai"}, "last_state": None})
    assert snap2.pan is None and snap2.tilt is None


# ===========================================================================
# the monitor: caching, transitions, fail-safe
# ===========================================================================
def test_monitor_caches_reads_within_poll_interval():
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock, poll_s=0.25)
    mon.current(); mon.current(); mon.current()
    assert bridge.state_reads == 1
    clock.t += 0.3
    mon.current()
    assert bridge.state_reads == 2


def test_monitor_unreachable_bridge_is_paused_and_never_raises():
    bridge = FakeStateBridge()
    bridge.raise_on_state = OSError("socket gone")
    mon = _monitor(bridge)
    snap = mon.current()
    assert not snap.drive_ai and not snap.readable
    assert mon.peek().paused_reason


def test_monitor_error_reply_is_paused():
    bridge = FakeStateBridge({"ok": False, "error": "bridge unreachable: no socket"})
    snap = _monitor(bridge).current()
    assert not snap.drive_ai


def test_monitor_ai_to_human_fires_human_once_and_bumps_epoch():
    events = []
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock, on_change=lambda k, s: events.append(k))
    e0 = mon.current().epoch          # the first read (unknown -> ai) is "resumed"
    events.clear()
    bridge.state = state_reply("human")
    clock.t += 1
    snap = mon.current()
    assert events == ["human"]
    assert snap.epoch == e0 + 1
    clock.t += 1
    mon.current()                     # still human: no second event
    assert events == ["human"]


def test_monitor_ai_to_unknown_is_paused_not_a_human_switch():
    events = []
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock, on_change=lambda k, s: events.append(k))
    mon.current()
    events.clear()
    bridge.raise_on_state = OSError("gone")
    clock.t += 1
    mon.current()
    bridge.raise_on_state = None
    bridge.state = state_reply("ai")
    clock.t += 1
    mon.current()
    assert events == ["paused", "resumed"]


def test_monitor_human_to_ai_fires_resumed():
    events = []
    clock = Clock()
    bridge = FakeStateBridge(state_reply("human"))
    mon = _monitor(bridge, clock=clock, on_change=lambda k, s: events.append(k))
    mon.current()
    assert events == []             # starting in human is not a transition
    bridge.state = state_reply("ai")
    clock.t += 1
    assert mon.current().drive_ai
    assert events == ["resumed"]


def test_monitor_camera_only_change_is_not_a_drive_transition():
    events = []
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai", "ai"))
    mon = _monitor(bridge, clock=clock, on_change=lambda k, s: events.append(k))
    mon.current()
    events.clear()
    bridge.state = state_reply("ai", "human")
    clock.t += 1
    snap = mon.current()
    assert snap.drive_ai and not snap.camera_ai
    assert events == []


def test_monitor_on_change_failure_is_logged_not_raised(caplog):
    def boom(kind, snap):
        raise RuntimeError("callback broke")
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock, on_change=boom)
    mon.current()
    bridge.state = state_reply("human")
    clock.t += 1
    with caplog.at_level(logging.WARNING, logger="brain.control_modes"):
        snap = mon.current()
    assert not snap.drive_ai
    assert any("on_change" in r.getMessage() for r in caplog.records)


def test_mode_rejected_pauses_and_forces_a_read_on_next_current():
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock)
    assert mon.current().drive_ai
    mon.mode_rejected()
    assert not mon.peek().drive_ai           # paused straight away
    reads_before = bridge.state_reads
    assert mon.current().drive_ai            # the next read says ai again
    assert bridge.state_reads == reads_before + 1


# ===========================================================================
# reflex loop: what is sent in each mode
# ===========================================================================
def test_drive_human_sends_nothing_and_clears_pending():
    bridge = FakeStateBridge(state_reply("human"))
    loop, pending = _reflex(bridge, _monitor(bridge), _Pending(dict(DRIVE_40, reason="go")))
    for _ in range(3):
        loop._tick()
    assert bridge.sent == []                 # no drive, no idle drive 0 0
    assert pending.get() is None
    assert "paused" in loop.last_result["reason"]


def test_drive_unknown_because_bridge_down_sends_nothing():
    bridge = FakeStateBridge()
    bridge.raise_on_state = OSError("no socket")
    loop, pending = _reflex(bridge, _monitor(bridge), _Pending(dict(DRIVE_40, reason="go")))
    loop._tick()
    loop._tick()
    assert bridge.sent == []
    assert pending.get() is None


def test_drive_ai_sends_idle_and_drive():
    bridge = FakeStateBridge(state_reply("ai"))
    loop, pending = _reflex(bridge, _monitor(bridge), _Pending(dict(DRIVE_40, reason="go")))
    loop._tick()
    pending.clear()
    loop._tick()
    assert bridge.sent == [DRIVE_40, IDLE_CMD]


@pytest.mark.parametrize("action", [PAN_90, {"cmd": "tilt", "tilt": 30, "reason": "x"}])
def test_camera_human_drops_pan_and_tilt_but_keeps_driving(action):
    bridge = FakeStateBridge(state_reply("ai", "human"))
    loop, pending = _reflex(bridge, _monitor(bridge), _Pending(action))
    loop._tick()
    assert bridge.sent == []                 # no pan/tilt sent
    assert pending.get() is None             # the one-shot is consumed
    pending.value = dict(DRIVE_40, reason="go")
    loop._tick()
    assert bridge.sent == [DRIVE_40]         # the drive still goes on


def test_camera_ai_still_sends_pan():
    bridge = FakeStateBridge(state_reply("ai", "ai"))
    loop, _ = _reflex(bridge, _monitor(bridge), _Pending(PAN_90))
    loop._tick()
    assert bridge.sent == [{"cmd": "pan", "angle": 90}]


def test_code_mode_reply_is_quiet_and_pauses_until_next_read(caplog):
    bridge = FakeStateBridge(state_reply("ai"))
    bridge.drive_reply = {"ok": False, "error": "drive is in human mode", "code": "mode"}
    loop, _ = _reflex(bridge, _monitor(bridge), _Pending(dict(DRIVE_40, reason="go")))
    caplog.clear()                           # #140: ignore the construction-time TTL warning
    loop._tick()                             # the send is rejected by the bridge
    assert bridge.sent == [DRIVE_40]
    with caplog.at_level(logging.DEBUG):
        loop._tick()                         # next tick: a fresh state read first
    first_send = bridge.events.index("send:drive")
    assert "state" in bridge.events[first_send + 1:]   # read before the next send
    assert not [r for r in caplog.records
                if r.levelno >= logging.WARNING and r.name.startswith("brain")]


def test_code_mode_reply_pauses_until_the_read_says_ai_again():
    bridge = FakeStateBridge(state_reply("ai"))
    bridge.drive_reply = {"ok": False, "error": "drive is in human mode", "code": "mode"}
    loop, _ = _reflex(bridge, _monitor(bridge), _Pending(dict(DRIVE_40, reason="go")))
    loop._tick()                             # rejected -> brain paused
    bridge.state = state_reply("human")      # the bridge really switched
    bridge.drive_reply = {"ok": True}
    loop._tick()                             # re-read says human: nothing sent
    assert bridge.sent == [DRIVE_40]


def test_stop_in_human_mode_sends_no_final_stop():
    bridge = FakeStateBridge(state_reply("human"))
    loop, _ = _reflex(bridge, _monitor(bridge))
    loop._tick()                             # populates the cache: human
    loop.stop()
    assert bridge.sent == []


def test_stop_in_ai_mode_sends_final_stop():
    bridge = FakeStateBridge(state_reply("ai"))
    loop, _ = _reflex(bridge, _monitor(bridge))
    loop._tick()
    loop.stop()
    assert bridge.sent[-1] == IDLE_CMD


def test_failing_monitor_counts_as_paused():
    class Broken:
        def current(self):
            raise RuntimeError("monitor broke")

        def peek(self):
            raise RuntimeError("monitor broke")

    bridge = FakeStateBridge(state_reply("ai"))
    loop, _ = _reflex(bridge, Broken(), _Pending(DRIVE_40))
    loop._tick()
    assert bridge.sent == []                 # the tick is paused
    loop.stop()
    assert bridge.sent == [IDLE_CMD]         # the shutdown stop is still sent


# ===========================================================================
# deliberation loop: no VLM call while paused, prompt for camera human
# ===========================================================================
def _delib(bridge, modes, localai=None, pending=None, task="find the ball", frames=None):
    tq = TaskQueue()
    if task is not None:
        tq.set(task)
    pa = pending if pending is not None else PendingAction()
    loop = DeliberationLoop(FakeGrabber(frames), localai or FakeLocalAI(), pa, tq,
                            hz=100, modes=modes)
    return loop, pa


def test_drive_human_makes_no_vlm_call_and_clears_pending():
    bridge = FakeStateBridge(state_reply("human"))
    localai = FakeLocalAI()
    pa = PendingAction()
    pa.set(DRIVE_40)
    loop, pa = _delib(bridge, _monitor(bridge), localai=localai, pending=pa)
    grabber = loop._grabber
    loop._tick()
    loop._tick()
    assert localai.chat_calls == []
    assert grabber.calls == 0                # not even frames are grabbed
    assert not pa.has()


def test_drive_unknown_makes_no_vlm_call():
    bridge = FakeStateBridge()
    bridge.raise_on_state = OSError("no socket")
    localai = FakeLocalAI()
    loop, pa = _delib(bridge, _monitor(bridge), localai=localai)
    loop._tick()
    assert localai.chat_calls == []


def test_drive_ai_calls_the_vlm_and_sets_pending():
    bridge = FakeStateBridge(state_reply("ai"))
    localai = FakeLocalAI()
    loop, pa = _delib(bridge, _monitor(bridge), localai=localai)
    loop._tick()
    assert len(localai.chat_calls) == 1
    assert pa.get()["cmd"] == "drive"


def test_answer_from_before_a_mode_change_is_discarded():
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock)

    def switch_to_human():
        bridge.state = state_reply("human")
        clock.t += 1                         # the next read is due

    localai = FakeLocalAI(on_chat=switch_to_human)
    loop, pa = _delib(bridge, mon, localai=localai)
    loop._tick()
    assert len(localai.chat_calls) == 1      # the call was made while ai
    assert not pa.has()                      # but its answer is not kept


def test_answer_from_an_earlier_ai_session_is_discarded_even_if_ai_again():
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock)

    def human_then_ai():
        mon.refresh()                        # the switch is seen by a read ...
        bridge.state = state_reply("human")
        mon.refresh()
        bridge.state = state_reply("ai")
        mon.refresh()                        # ... and ai again: a new session

    localai = FakeLocalAI(on_chat=human_then_ai)
    loop, pa = _delib(bridge, mon, localai=localai)
    loop._tick()
    assert not pa.has()


def test_camera_human_prompt_says_so_and_gives_pan_tilt():
    bridge = FakeStateBridge(state_reply("ai", "human", pan=35, tilt=80))
    localai = FakeLocalAI()
    loop, _ = _delib(bridge, _monitor(bridge), localai=localai)
    loop._tick()
    user = localai.chat_calls[0]["messages"][1]["content"]
    assert "human operator controls the camera" in user
    assert "pan=35" in user and "tilt=80" in user


def test_camera_ai_prompt_has_no_camera_note():
    bridge = FakeStateBridge(state_reply("ai", "ai", pan=35, tilt=80))
    localai = FakeLocalAI()
    loop, _ = _delib(bridge, _monitor(bridge), localai=localai)
    loop._tick()
    user = localai.chat_calls[0]["messages"][1]["content"]
    assert "human operator" not in user


def test_build_vlm_prompt_camera_note_survives_a_custom_template():
    msgs = build_vlm_prompt("t", None, user_prompt_template="Task: {task}",
                            camera_human={"pan": None, "tilt": 12})
    assert msgs[1]["content"].startswith("Task: t")
    assert "pan=unknown" in msgs[1]["content"] and "tilt=12" in msgs[1]["content"]


def test_build_vlm_prompt_without_camera_arg_is_unchanged():
    base = build_vlm_prompt("t", None)
    assert "human operator" not in base[1]["content"]


# ===========================================================================
# Brain: the transitions (cancel / pause), no stale pending, state()
# ===========================================================================
def _brain(tmp_path, bridge, *, human_mode_task="cancel", localai=None):
    cfg = BrainConfig(**{
        **BrainConfig().__dict__,
        "task_file": str(tmp_path / "task.json"),
        "state_file": str(tmp_path / "state.json"),
        "human_mode_task": human_mode_task,
        "brain_state_file": str(tmp_path / "brain_state.json"),
    })
    return Brain(cfg, bridge=bridge, grabber=FakeGrabber(),
                 localai=localai or FakeLocalAI(), task_queue=TaskQueue(),
                 pending_action=PendingAction())


def test_switch_to_human_with_cancel_clears_task_file_and_pending(tmp_path):
    bridge = FakeStateBridge(state_reply("ai"))
    brain = _brain(tmp_path, bridge)
    brain.set_task("find the ball")
    brain._pending.set(DRIVE_40)
    brain._modes.refresh()
    bridge.state = state_reply("human")
    brain._modes.refresh()
    assert brain.task_queue.current() is None
    assert read_task_file(brain._cfg.task_file) is None
    assert not brain._pending.has()


def test_switch_to_human_with_pause_keeps_task_and_resumes_on_ai(tmp_path):
    bridge = FakeStateBridge(state_reply("ai"))
    brain = _brain(tmp_path, bridge, human_mode_task="pause")
    brain.set_task("find the ball")
    brain._pending.set(DRIVE_40)
    brain._modes.refresh()
    bridge.state = state_reply("human")
    brain._modes.refresh()
    assert brain.task_queue.current() == "find the ball"
    assert read_task_file(brain._cfg.task_file) == "find the ball"
    assert not brain._pending.has()
    # back to ai: the task is still there, no stale pending is revived ...
    bridge.state = state_reply("ai")
    brain._modes.refresh()
    assert brain.task_queue.current() == "find the ball"
    assert not brain._pending.has()
    # ... and the deliberation loop makes a fresh proposal from the kept task
    brain._deliberation._tick()
    assert brain._pending.has()
    assert brain._pending.get()["reason"] == "heading to goal"


def test_return_to_ai_never_resumes_a_stale_pending_action(tmp_path):
    bridge = FakeStateBridge(state_reply("ai"))
    brain = _brain(tmp_path, bridge, human_mode_task="pause")
    brain.set_task("find the ball")
    brain._pending.set(DRIVE_40)
    bridge.state = state_reply("human")
    brain._modes.refresh()
    bridge.state = state_reply("ai")
    brain._modes.refresh()
    assert not brain._pending.has()
    # the reflex loop, now in ai, sends idle, not the old drive
    brain._reflex._tick()
    assert DRIVE_40 not in bridge.sent


def test_state_shows_modes_and_why_paused(tmp_path):
    bridge = FakeStateBridge(state_reply("human", "ai", maintenance=True, pan=5, tilt=6))
    brain = _brain(tmp_path, bridge)
    brain._modes.refresh()
    modes = brain.state()["modes"]
    assert modes["drive"] == "human" and modes["camera"] == "ai"
    assert modes["maintenance"] is True
    assert modes["paused"] is True
    assert "human" in modes["paused_reason"]
    assert (modes["pan"], modes["tilt"]) == (5, 6)
    assert modes["human_mode_task"] == "cancel"
    assert brain.state()["config"]["human_mode_task"] == "cancel"


def test_state_with_bridge_down_is_paused_and_readable_false(tmp_path):
    bridge = FakeStateBridge()
    bridge.raise_on_state = OSError("gone")
    brain = _brain(tmp_path, bridge)
    modes = brain.state()["modes"]
    assert modes["paused"] is True and modes["readable"] is False
    assert modes["drive"] is None


# ===========================================================================
# config: human_mode_task (default, env, invalid value)
# ===========================================================================
def test_human_mode_task_default_is_cancel(tmp_path):
    assert BrainConfig().human_mode_task == "cancel"
    assert load_config(path=tmp_path / "missing.yaml", env={}).human_mode_task == "cancel"


def test_shipped_brain_yaml_sets_human_mode_task_cancel():
    assert load_config(path=default_config_path(), env={}).human_mode_task == "cancel"


def test_human_mode_task_yaml_is_normalised(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("human_mode_task: '  PAUSE '\n")
    assert load_config(path=y, env={}).human_mode_task == "pause"


def test_human_mode_task_env_overrides_yaml(tmp_path):
    y = tmp_path / "brain.yaml"
    y.write_text("human_mode_task: cancel\n")
    c = load_config(path=y, env={"TANKIE_HUMAN_MODE_TASK": "pause"})
    assert c.human_mode_task == "pause"


@pytest.mark.parametrize("env_value", ["stop", "resume", "", "1"])
def test_human_mode_task_invalid_env_falls_back_to_cancel(tmp_path, env_value, caplog):
    y = tmp_path / "brain.yaml"
    y.write_text("human_mode_task: pause\n")
    with caplog.at_level(logging.WARNING, logger="brain.config"):
        c = load_config(path=y, env={"TANKIE_HUMAN_MODE_TASK": env_value})
    # "" is treated as unset by the loader (like the other env vars): yaml wins
    if env_value == "":
        assert c.human_mode_task == "pause"
    else:
        assert c.human_mode_task == "cancel"
        assert any("human_mode_task" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("yaml_value", ["stop", "true", "[pause]"])
def test_human_mode_task_invalid_yaml_falls_back_to_cancel(tmp_path, yaml_value):
    y = tmp_path / "brain.yaml"
    y.write_text(f"human_mode_task: {yaml_value}\n")
    assert load_config(path=y, env={}).human_mode_task == "cancel"


# ===========================================================================
# brain_cli state: the modes, from the bridge state file
# ===========================================================================
def _cli_cfg(tmp_path, human_mode_task="cancel"):
    return BrainConfig(**{
        **BrainConfig().__dict__,
        "task_file": str(tmp_path / "task.json"),
        "state_file": str(tmp_path / "state.json"),
        "human_mode_task": human_mode_task,
        "brain_state_file": str(tmp_path / "brain_state.json"),
    })


def test_cli_state_shows_human_drive_as_paused(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({
        "control": {"drive": "human", "camera": "ai"},
        "maintenance": True,
        "last_state": {"pan": 40, "tilt": 50},
    }))
    modes = build_state(_cli_cfg(tmp_path))["modes"]
    assert modes["readable"] is True
    assert modes["drive"] == "human" and modes["camera"] == "ai"
    assert modes["maintenance"] is True
    assert modes["paused"] is True and "human" in modes["paused_reason"]
    assert (modes["pan"], modes["tilt"]) == (40, 50)
    assert modes["source"] == "state_file"
    assert modes["human_mode_task"] == "cancel"


def test_cli_state_with_no_state_file_is_paused(tmp_path):
    modes = build_state(_cli_cfg(tmp_path))["modes"]
    assert modes["readable"] is False and modes["paused"] is True


def test_cli_state_pretty_shows_the_modes(tmp_path, capsys):
    (tmp_path / "state.json").write_text(json.dumps({
        "control": {"drive": "ai", "camera": "human"}, "maintenance": False}))
    assert cmd_state(_cli_cfg(tmp_path, "pause"), pretty=True) == 0
    out = capsys.readouterr().out
    assert "Modes" in out
    assert "drive: ai" in out
    assert "camera: human" in out
    assert "paused: no" in out
    assert "human_mode_task: pause" in out


def test_cli_state_json_includes_modes(tmp_path, capsys):
    assert cmd_state(_cli_cfg(tmp_path), pretty=False) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["modes"]["paused"] is True
    assert data["config"]["human_mode_task"] == "cancel"


# ===========================================================================
# follow-up (#195): a readable human after an unreachable gap is still a
# switch to human; an outage alone never cancels; the task poller cannot
# restore a task that clear_task has just removed.
# ===========================================================================
def _go_ai_then_unreachable(bridge, brain):
    """Drive ai with a task and a pending action, then one failed read."""
    brain.set_task("find the ball")
    brain._pending.set(DRIVE_40)
    brain._modes.refresh()                   # readable ai
    bridge.raise_on_state = OSError("bridge restarting")
    brain._modes.refresh()                   # unreadable: paused, not a switch


def test_ai_unreachable_then_human_cancels_the_task(tmp_path):
    bridge = FakeStateBridge(state_reply("ai"))
    brain = _brain(tmp_path, bridge, human_mode_task="cancel")
    _go_ai_then_unreachable(bridge, brain)
    bridge.raise_on_state = None
    bridge.state = state_reply("human")      # the restarted bridge: human/human
    brain._modes.refresh()
    assert brain.task_queue.current() is None
    assert read_task_file(brain._cfg.task_file) is None
    assert not brain._pending.has()


def test_ai_unreachable_then_human_keeps_the_task_with_pause(tmp_path):
    bridge = FakeStateBridge(state_reply("ai"))
    brain = _brain(tmp_path, bridge, human_mode_task="pause")
    _go_ai_then_unreachable(bridge, brain)
    bridge.raise_on_state = None
    bridge.state = state_reply("human")
    brain._modes.refresh()
    assert brain.task_queue.current() == "find the ball"
    assert read_task_file(brain._cfg.task_file) == "find the ball"
    assert not brain._pending.has()


def test_ai_unreachable_then_ai_does_not_cancel_the_task(tmp_path):
    """The deliberate case: a bridge outage pauses but keeps the task."""
    bridge = FakeStateBridge(state_reply("ai"))
    brain = _brain(tmp_path, bridge, human_mode_task="cancel")
    _go_ai_then_unreachable(bridge, brain)
    bridge.raise_on_state = None
    bridge.state = state_reply("ai")
    brain._modes.refresh()
    assert brain.task_queue.current() == "find the ball"
    assert read_task_file(brain._cfg.task_file) == "find the ball"


def test_startup_unreachable_then_human_does_not_fire_human():
    """No ai session before: an unreadable gap then human is not a switch."""
    events = []
    bridge = FakeStateBridge()
    bridge.raise_on_state = OSError("no socket yet")
    mon = _monitor(bridge, on_change=lambda k, s: events.append(k))
    mon.refresh()
    bridge.raise_on_state = None
    bridge.state = state_reply("human")
    mon.refresh()
    assert "human" not in events
    assert events == []


def test_repeated_human_readings_fire_human_once():
    events = []
    clock = Clock()
    bridge = FakeStateBridge(state_reply("ai"))
    mon = _monitor(bridge, clock=clock, on_change=lambda k, s: events.append(k))
    mon.refresh()                            # ai
    bridge.raise_on_state = OSError("gap")
    mon.refresh()                            # paused (unreadable)
    bridge.raise_on_state = None
    bridge.state = state_reply("human")
    mon.refresh()                            # the switch, seen after the gap
    mon.refresh()                            # still human
    clock.t += 1
    mon.current()                            # still human, cache expired
    assert events == ["resumed", "paused", "human"]


def test_task_poller_cannot_restore_a_task_cleared_during_its_read(tmp_path, monkeypatch):
    """Race (#195 follow-up): the poller read the old task from the file, then a
    mode switch clears the task. The poller must not put the old task back.

    The poller is paused right after its file read (inside the json.load it
    makes); clear_task runs meanwhile. With the task lock, clear_task waits for
    the poller, then the poller sees the cleared file. Without it, clear_task
    runs inside the poller's read and the old task comes back.
    """
    import threading
    import brain.brain as brain_mod

    bridge = FakeStateBridge(state_reply("ai"))
    brain = _brain(tmp_path, bridge, human_mode_task="cancel")
    brain.set_task("find the ball")

    real_load = brain_mod.json.load
    reached, gate = threading.Event(), threading.Event()

    def paused_load(f):
        data = real_load(f)                  # the poller has read the old task
        reached.set()
        gate.wait(2.0)                       # ... and is paused here
        return data

    monkeypatch.setattr(brain_mod.json, "load", paused_load)
    poller = threading.Thread(target=brain._poll_task_file_once)
    poller.start()
    assert reached.wait(2.0)
    clearer = threading.Thread(target=brain.clear_task)
    clearer.start()
    clearer.join(0.3)                        # without the fix it finishes here
    gate.set()
    poller.join(2.0)
    clearer.join(2.0)
    monkeypatch.setattr(brain_mod.json, "load", real_load)
    assert brain.task_queue.current() is None
    assert read_task_file(brain._cfg.task_file) is None
