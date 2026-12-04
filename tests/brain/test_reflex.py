"""Offline unit tests for the reflex System 1 safety net (issue #80, T4).

Run from the repo root:  ``pytest tests/brain/ -q``

No tank, no Pi, no LocalAI, no real bridge. The pure :class:`ReflexController`
is exercised directly (the full A1–A4 decision matrix); the
:class:`BridgeClient` is exercised against a real Unix socket served by a
fake in-process bridge (happy path / timeout / missing socket / malformed
response); the :class:`ReflexLoop` thread is exercised with fake
grabber/localai/bridge to prove the safety invariants:

  * invariant 2 — a center-lane obstacle always yields ``drive 0 0``
    (pre-empting any pending action);
  * invariant 4 — no frame / detect() failed => ``drive 0 0``;
  * A2 — obstacle avoidance is ON by default-OFF (``reflex_obstacle_enabled``)
    and the switch works both ways;
  * A4 — idle keep-alive ``drive 0 0`` every tick, or with
    ``idle_keepalive=False`` one confirmed stop on going idle and then quiet
    (obstacle and pending stops are always sent);
  * ``stop()`` always sends one final ``drive 0 0``.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time

import numpy as np
import pytest

from brain.bridge_client import BridgeClient
from brain.reflex import IDLE_CMD, ReflexController, ReflexLoop, frame_to_b64

IMG_W, IMG_H = 640, 480


def det(class_name, cx, cy, w=60, h=60, conf=0.9):
    """A detection dict centred at (cx, cy)."""
    return {
        "class_name": class_name,
        "x": cx - w / 2.0,
        "y": cy - h / 2.0,
        "w": w,
        "h": h,
        "confidence": conf,
    }


def controller(**over) -> ReflexController:
    base = dict(enabled=True, steer_around=60, arc_speed=40, max_speed=40, max_steer=255)
    base.update(over)
    return ReflexController(**base)


# ===========================================================================
# ReflexController — the pure decision matrix
# ===========================================================================

def test_clear_no_pending_is_idle():
    r = controller().decide([], IMG_W, IMG_H)
    assert (r.cmd, r.speed, r.steer) == ("drive", 0, 0)
    assert r.preempted is False
    assert r.reason == "idle"


def test_clear_pending_drive_passes_through_clamped():
    r = controller().decide([], IMG_W, IMG_H, pending={"cmd": "drive", "speed": 99, "steer": -150, "reason": "go"})
    assert r.cmd == "drive"
    assert r.speed == 40          # clamped to max_speed (40)
    assert r.steer == -150        # within the full steer range (±255, #104) — not clamped
    assert r.preempted is False
    assert r.reason == "go"


def test_to_bridge_cmd_is_pure_passthrough_of_result():
    # to_bridge_cmd() never re-introduces a pending value the reflex
    # overrode: it is a pure passthrough of the ReflexResult (a stop stays a
    # stop). The ReflexResult is already clamped to min(AUTO_PROFILE, ±255);
    # the bridge is the real enforcement layer (issue #31).
    c = controller()
    r = c.decide([], IMG_W, IMG_H, pending={"cmd": "drive", "speed": 50, "steer": 150})
    assert (r.speed, r.steer) == (40, 150)   # steer 150 within full range (±255, #104)
    assert c.to_bridge_cmd(r, {"cmd": "drive", "speed": 50, "steer": 150}) == {
        "cmd": "drive", "speed": 40, "steer": 150
    }


def test_clear_pending_pan_passthrough():
    r = controller().decide([], IMG_W, IMG_H, pending={"cmd": "pan", "pan": 45, "reason": "look left"})
    assert r.cmd == "pan"
    assert r.preempted is False
    assert r.reason == "look left"


def test_clear_pending_tilt_passthrough():
    r = controller().decide([], IMG_W, IMG_H, pending={"cmd": "tilt", "tilt": 120})
    assert r.cmd == "tilt"


def test_clear_pending_invalid_cmd_ignored():
    r = controller().decide([], IMG_W, IMG_H, pending={"cmd": "warp"})
    assert (r.cmd, r.speed, r.steer) == ("drive", 0, 0)
    assert "ignored" in r.reason


def test_center_obstacle_stops_and_preempts():
    # box centred in the lane, bottom at 0.9*H (close)
    obstacle = det("person", IMG_W / 2, 0.85 * IMG_H)
    r = controller().decide([obstacle], IMG_W, IMG_H,
                            pending={"cmd": "drive", "speed": 40, "steer": 0})
    assert (r.cmd, r.speed, r.steer) == ("drive", 0, 0)
    assert r.preempted is True
    assert "person" in r.reason and "in lane" in r.reason


def test_left_obstacle_arcs_right_around():
    # obstacle centred at 15% width (left of lane) -> steer RIGHT (positive)
    # while moving forward (issue #105: an arc, not a spin-in-place).
    obstacle = det("car", 0.15 * IMG_W, 0.85 * IMG_H)
    r = controller().decide([obstacle], IMG_W, IMG_H)
    assert r.cmd == "drive"
    assert r.speed == 40            # forward at max_speed (not 0 = spin)
    assert r.steer == 60
    assert "left" in r.reason


def test_right_obstacle_arcs_left_around():
    # obstacle centred at 85% width (right of lane) -> steer LEFT (negative)
    # while moving forward (issue #105: an arc, not a spin-in-place).
    obstacle = det("dog", 0.85 * IMG_W, 0.85 * IMG_H)
    r = controller().decide([obstacle], IMG_W, IMG_H)
    assert r.speed == 40
    assert r.steer == -60
    assert "right" in r.reason


def test_side_arc_uses_configured_arc_speed():
    # the arc speed follows arc_speed (configurable), not a hardcoded value.
    obstacle = det("car", 0.15 * IMG_W, 0.85 * IMG_H)
    r = controller(arc_speed=25).decide([obstacle], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (25, 60)


def test_side_arc_speed_independent_of_max_speed():
    # arc_speed and max_speed are independent: a low max_speed (cruise)
    # does not reduce the arc speed (which must overcome static friction).
    obstacle = det("car", 0.15 * IMG_W, 0.85 * IMG_H)
    r = controller(max_speed=10, arc_speed=40).decide([obstacle], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (40, 60)


def test_side_arc_preempts_pending_action():
    # a side obstacle still pre-empts a pending drive (reflex wins),
    # but the tank moves (arc) rather than idling.
    obstacle = det("person", 0.15 * IMG_W, 0.85 * IMG_H)
    r = controller().decide([obstacle], IMG_W, IMG_H,
                            pending={"cmd": "drive", "speed": 40, "steer": 0})
    assert r.preempted is True
    assert (r.speed, r.steer) == (40, 60)


# ===========================================================================
# Obstruction priority (issue #108) — a front (in-pathway) stop must win over
# a CLOSER side obstacle. The pathway is tested against every close blocker
# before any side arc is considered.
# ===========================================================================

def test_front_stop_wins_over_closer_side_obstacle():
    # Issue #108 acceptance case 1: a front obstacle (bottom=360, close)
    # AND a closer side obstacle (bottom=432) -> STOP. The side obstacle
    # is "more threatening" by proximity, but it is not in the pathway,
    # so it must not override the front stop. (Before the fix: arc.)
    front = det("person", IMG_W / 2, 0.85 * IMG_H)          # bottom = 360
    side = det("car", 0.15 * IMG_W, 0.89 * IMG_H)           # bottom = 432
    r = controller().decide([front, side], IMG_W, IMG_H)
    assert (r.cmd, r.speed, r.steer) == ("drive", 0, 0)
    assert "person" in r.reason and "in lane" in r.reason


def test_front_stop_wins_over_closer_side_obstacle_right_side():
    # Same priority rule with the closer obstacle on the RIGHT.
    front = det("car", IMG_W / 2, 0.85 * IMG_H)
    side = det("dog", 0.85 * IMG_W, 0.90 * IMG_H)
    r = controller().decide([front, side], IMG_W, IMG_H)
    assert (r.cmd, r.speed, r.steer) == ("drive", 0, 0)
    assert "in lane" in r.reason


def test_front_stop_wins_over_closer_side_with_pending_drive():
    # Issue #108 + invariant 2: the front stop still pre-empts a pending
    # drive even when a closer side obstacle is in frame.
    front = det("person", IMG_W / 2, 0.85 * IMG_H)
    side = det("car", 0.15 * IMG_W, 0.90 * IMG_H)
    r = controller().decide(
        [front, side], IMG_W, IMG_H,
        pending={"cmd": "drive", "speed": 40, "steer": 0})
    assert (r.cmd, r.speed, r.steer) == ("drive", 0, 0)
    assert r.preempted is True
    assert "in lane" in r.reason


def test_side_only_still_arcs_left():
    # Issue #108 acceptance case 2: side obstacle only (no close in-lane
    # blocker) -> arc around it, unchanged from issue #105 behaviour.
    side = det("car", 0.15 * IMG_W, 0.85 * IMG_H)
    r = controller().decide([side], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (40, 60)
    assert "left" in r.reason


def test_side_only_still_arcs_right():
    side = det("dog", 0.85 * IMG_W, 0.85 * IMG_H)
    r = controller().decide([side], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (40, -60)
    assert "right" in r.reason


def test_two_side_obstacles_arcs_around_closest():
    # Two side obstacles, both close, pathway clear -> arc around the
    # CLOSER one (lowest box bottom). Here the right one is closer, so
    # the arc must steer LEFT (away from right).
    left_far = det("car", 0.10 * IMG_W, 0.80 * IMG_H)   # bottom = 384
    right_close = det("dog", 0.90 * IMG_W, 0.90 * IMG_H)  # bottom = 432
    r = controller().decide([left_far, right_close], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (40, -60)
    assert "dog" in r.reason and "right" in r.reason


def test_far_front_plus_closer_side_still_arcs():
    # A front obstacle that is NOT close (below the min_bottom_ratio
    # threshold) does not create a stop — the closer side obstacle still
    # gets its arc. (The pathway test only applies to CLOSE blockers.)
    front_far = det("person", IMG_W / 2, 0.45 * IMG_H)   # bottom = 240 < 336
    side = det("car", 0.15 * IMG_W, 0.85 * IMG_H)
    r = controller().decide([front_far, side], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (40, 60)
    assert "arc-around" in r.reason


def test_loop_front_stop_wins_over_closer_side():
    # The same priority rule through the live ReflexLoop thread: a front
    # stop + closer side obstacle -> the bridge receives drive 0 0.
    bridge = FakeBridge()
    dets = [det("person", IMG_W / 2, 0.85 * IMG_H),
            det("car", 0.15 * IMG_W, 0.90 * IMG_H)]
    loop = ReflexLoop(
        FakeGrabber(_frame()),
        FakeLocalAI({"ok": True, "detections": dets}),
        controller(), bridge,
        pending_action=lambda: {"cmd": "drive", "speed": 40, "steer": 0}, hz=100)
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == IDLE_CMD  # front stop pre-empts the drive
    finally:
        loop.stop()


def test_non_blocking_class_is_clear():
    obstacle = det("cup", IMG_W / 2, 0.9 * IMG_H)
    r = controller().decide([obstacle], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (0, 0) and r.reason == "idle"


def test_far_obstacle_is_clear():
    # bottom at 0.5*H < 0.7*H threshold -> not close
    obstacle = det("person", IMG_W / 2, 0.45 * IMG_H)
    r = controller().decide([obstacle], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (0, 0) and r.reason == "idle"


def test_disabled_mode_ignores_obstacles():
    # A2: default-off switch — an in-lane obstacle is ignored when disabled
    obstacle = det("person", IMG_W / 2, 0.9 * IMG_H)
    r = controller(enabled=False).decide([obstacle], IMG_W, IMG_H)
    assert (r.cmd, r.speed, r.steer) == ("drive", 0, 0)
    assert r.reason == "idle"


def test_custom_block_classes():
    # A1: configurable list — "cup" blocks when added, "person" doesn't
    c = controller(block_classes=("cup",))
    assert c.decide([det("person", IMG_W / 2, 0.9 * IMG_H)], IMG_W, IMG_H).reason == "idle"
    assert "cup" in c.decide([det("cup", IMG_W / 2, 0.9 * IMG_H)], IMG_W, IMG_H).reason


# ===========================================================================
# Coordinate convention (issue #102) — pin that the reflex geometry operates in
# PIXELS of the sent image, matching LocalAI's rfdetr-base output (verified
# empirically: boxes scale with the sent image size).
# ===========================================================================

def test_geometry_uses_sent_image_pixel_convention():
    # A person whose box bottom is at 0.9 * IMG_H (pixels) and centered in the
    # lane is "close" and "in lane" -> stop. This pins the pixel convention:
    # the controller compares box coords against IMG_W/IMG_H (the sent frame
    # size), NOT against normalized [0..1] values.
    obstacle = det("person", IMG_W / 2, 0.85 * IMG_H)
    r = controller().decide([obstacle], IMG_W, IMG_H)
    assert (r.speed, r.steer) == (0, 0)
    assert "person" in r.reason and "in lane" in r.reason


def test_geometry_rejects_normalized_coords_as_close():
    # If a (hypothetical) server returned NORMALIZED coords (x,y,w,h in [0..1])
    # and we (wrongly) treated them as pixels, a box at y=0.85 would be at
    # 0.85px — far from the bottom — and NOT be considered close. This test
    # documents that the pixel convention is what makes the geometry work:
    # a real "close" box must have y+h near IMG_H (pixels), not near 1.0.
    normalized_like = det("person", 0.5, 0.85, w=0.05, h=0.05)  # [0..1] coords
    r = controller().decide([normalized_like], IMG_W, IMG_H)
    # 0.85 + 0.05 = 0.90 px << 0.70 * 480 = 336 px -> NOT close -> idle
    assert r.reason == "idle"


def test_frame_size_non_numpy_degenerates_to_safe():
    # _frame_size() returns (1, 1) for a non-numpy frame, which degenerates the
    # geometry to "nothing is close" (safe default). Pin this behaviour.
    from brain.reflex import _frame_size
    assert _frame_size(object()) == (1, 1)
    assert _frame_size(None) == (1, 1)
    # A numpy-style frame with shape (H, W, C) -> (W, H)
    class Fake:
        shape = (480, 640, 3)
    assert _frame_size(Fake()) == (640, 480)


def test_to_bridge_cmd_drive_and_pan():
    c = controller()
    r = c.decide([], IMG_W, IMG_H, pending={"cmd": "drive", "speed": 20, "steer": 5})
    assert c.to_bridge_cmd(r, {"cmd": "drive", "speed": 20, "steer": 5}) == {"cmd": "drive", "speed": 20, "steer": 5}
    rp = c.decide([], IMG_W, IMG_H, pending={"cmd": "pan", "pan": 45})
    assert c.to_bridge_cmd(rp, {"cmd": "pan", "pan": 45}) == {"cmd": "pan", "angle": 45}
    rt = c.decide([], IMG_W, IMG_H, pending={"cmd": "tilt", "tilt": 130})
    assert c.to_bridge_cmd(rt, {"cmd": "tilt", "tilt": 130}) == {"cmd": "tilt", "angle": 130}


# ===========================================================================
# BridgeClient — real Unix socket, fake in-process bridge
# ===========================================================================

class _FakeBridgeServer:
    """Serves one JSON line per connection on a real Unix socket."""

    def __init__(self, path, responder):
        self.path = path
        self.responder = responder
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(4)
        self.sock.settimeout(2.0)
        self.requests = []
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            self.requests.append(json.loads(data.decode().strip()))
            self.responder(conn)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except OSError:
            pass


@pytest.fixture
def sock_path(tmp_path):
    p = str(tmp_path / "bridge.sock")
    yield p
    try:
        os.unlink(p)
    except OSError:
        pass


def test_bridge_client_send_happy(sock_path):
    server = _FakeBridgeServer(sock_path, lambda c: c.sendall(b'{"ok":true}\n'))
    try:
        r = BridgeClient(sock_path, timeout_s=1.0).send({"cmd": "drive", "speed": 10, "steer": 0})
        assert r == {"ok": True}
        # Issue #192: the brain is an AI source, so every command carries src=brain.
        assert server.requests[-1] == {"cmd": "drive", "speed": 10, "steer": 0, "src": "brain"}
    finally:
        server.close()


def test_bridge_client_timeout_is_data(sock_path):
    def hang(conn):
        time.sleep(1.0)  # longer than the client's 0.2s timeout
        conn.sendall(b'{"ok":true}\n')

    server = _FakeBridgeServer(sock_path, hang)
    try:
        r = BridgeClient(sock_path, timeout_s=0.2).send({"cmd": "drive", "speed": 0, "steer": 0})
        assert r["ok"] is False and "timeout" in r["error"]
    finally:
        server.close()


def test_bridge_client_missing_socket_is_data(tmp_path):
    missing = str(tmp_path / "nope.sock")
    r = BridgeClient(missing, timeout_s=0.2).send({"cmd": "drive", "speed": 0, "steer": 0})
    assert r["ok"] is False and "unreachable" in r["error"]


def test_bridge_client_malformed_response_is_data(sock_path):
    server = _FakeBridgeServer(sock_path, lambda c: c.sendall(b"not json at all\n"))
    try:
        r = BridgeClient(sock_path, timeout_s=1.0).send({"cmd": "drive", "speed": 0, "steer": 0})
        assert r["ok"] is False and "malformed" in r["error"]
    finally:
        server.close()


# ===========================================================================
# ReflexLoop — fakes for grabber / localai / bridge
# ===========================================================================

class FakeGrabber:
    def __init__(self, frame=None):
        self.frame = frame

    def read_latest(self):
        return self.frame


class FakeLocalAI:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def detect(self, image_b64, min_confidence=0.5):
        self.calls.append((image_b64, min_confidence))
        return self.result


class FakeBridge:
    def __init__(self, result=None):
        self.result = result if result is not None else {"ok": True}
        self.sent = []

    def send(self, cmd):
        self.sent.append(cmd)
        return self.result


def _frame():
    return np.zeros((IMG_H, IMG_W, 3), dtype=np.uint8)


def _wait_until(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_loop_no_frame_sends_idle():
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(None), FakeLocalAI({"ok": True, "detections": []}),
                      controller(), bridge, hz=100)
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == IDLE_CMD
    finally:
        loop.stop()


def test_loop_detect_fail_sends_idle():
    # invariant 4: server unreachable => stop
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(_frame()), FakeLocalAI({"ok": False, "error": "501"}),
                      controller(), bridge, hz=100)
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == IDLE_CMD
    finally:
        loop.stop()


def test_loop_detect_ok_pending_drive_forwarded():
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(_frame()), FakeLocalAI({"ok": True, "detections": []}),
                      controller(), bridge,
                      pending_action=lambda: {"cmd": "drive", "speed": 25, "steer": 0}, hz=100)
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == {"cmd": "drive", "speed": 25, "steer": 0}
    finally:
        loop.stop()


def test_loop_enabled_center_obstacle_stops():
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()),
        FakeLocalAI({"ok": True, "detections": [det("person", IMG_W / 2, 0.85 * IMG_H)]}),
        controller(), bridge,
        pending_action=lambda: {"cmd": "drive", "speed": 40, "steer": 0}, hz=100)
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == IDLE_CMD  # stop pre-empts the pending drive
    finally:
        loop.stop()


def test_loop_disabled_obstacle_ignored():
    # A2: switch off -> the obstacle is ignored, pending drive passes through
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()),
        FakeLocalAI({"ok": True, "detections": [det("person", IMG_W / 2, 0.85 * IMG_H)]}),
        controller(enabled=False), bridge,
        pending_action=lambda: {"cmd": "drive", "speed": 15, "steer": 0}, hz=100)
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == {"cmd": "drive", "speed": 15, "steer": 0}
    finally:
        loop.stop()


# --- issue #99: detect() is only called when obstacle avoidance is enabled ---

def test_loop_disabled_detect_not_called():
    """#99: when controller.enabled=False, detect() must never be called —
    a dead/missing detector must not block the VLM path."""
    localai = FakeLocalAI({"ok": False, "error": "501"})
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), localai,
        controller(enabled=False), bridge,
        pending_action=lambda: {"cmd": "drive", "speed": 25, "steer": 0},
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == {"cmd": "drive", "speed": 25, "steer": 0}
        assert localai.calls == []  # detect() was never called
    finally:
        loop.stop()


def test_loop_disabled_detect_fail_pending_drive_forwarded():
    """#99: disabled + detect() would fail + pending drive → drive forwarded.
    This is the exact scenario that was broken before the fix: the detector
    was required to succeed even when obstacle avoidance was off."""
    localai = FakeLocalAI({"ok": False, "error": "501"})
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), localai,
        controller(enabled=False), bridge,
        pending_action=lambda: {"cmd": "drive", "speed": 30, "steer": -10},
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        # The pending drive passes through despite detect() failing
        assert bridge.sent[0] == {"cmd": "drive", "speed": 30, "steer": -10}
    finally:
        loop.stop()


def test_loop_disabled_no_pending_sends_idle():
    """#99: disabled + no pending action → idle keep-alive (no crash)."""
    localai = FakeLocalAI({"ok": False, "error": "501"})
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), localai,
        controller(enabled=False), bridge,
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == IDLE_CMD
    finally:
        loop.stop()


def test_loop_enabled_detect_fail_stops():
    """#99 (invariant 4 preserved): enabled + detect() fails → drive 0 0.
    When obstacle avoidance IS enabled, a dead detector is a hard stop."""
    localai = FakeLocalAI({"ok": False, "error": "501"})
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), localai,
        controller(enabled=True), bridge,
        pending_action=lambda: {"cmd": "drive", "speed": 40, "steer": 0},
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        assert bridge.sent[0] == IDLE_CMD  # stop pre-empts the pending drive
        assert len(localai.calls) >= 1     # detect() WAS called
    finally:
        loop.stop()


def test_loop_quiet_idle_when_keepalive_disabled():
    # A4: idle_keepalive=False + nothing to do => one stop, then the loop
    # stays silent (it used to send nothing at all, so a driving tank was
    # never stopped; see the tests below).
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(_frame()), FakeLocalAI({"ok": True, "detections": []}),
                      controller(), bridge, hz=100, idle_keepalive=False)
    loop.start()
    try:
        assert _wait_until(lambda: bridge.sent)
        time.sleep(0.15)
        assert bridge.sent == [IDLE_CMD]
    finally:
        loop.stop()


# ---------------------------------------------------------------------------
# A4 (#184): idle_keepalive=False sends one stop on idle, then stays quiet.
# The tests drive _tick() directly so each tick is deterministic.
# ---------------------------------------------------------------------------

class _Pending:
    """A pending-action slot: ``get`` / ``clear`` like PendingAction."""

    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def clear(self):
        self.value = None


def _tick_loop(*, keepalive=False, enabled=False, grabber=None, localai=None,
               bridge=None, pending=None):
    pending = pending if pending is not None else _Pending()
    loop = ReflexLoop(
        grabber if grabber is not None else FakeGrabber(_frame()),
        localai if localai is not None else FakeLocalAI({"ok": True, "detections": []}),
        controller(enabled=enabled),
        bridge if bridge is not None else FakeBridge(),
        pending_action=pending.get,
        pending_clear=pending.clear,
        hz=100,
        idle_keepalive=keepalive,
    )
    return loop, pending


DRIVE_40 = {"cmd": "drive", "speed": 40, "steer": 0}


def test_quiet_driving_to_idle_sends_exactly_one_stop():
    bridge = FakeBridge()
    loop, pending = _tick_loop(bridge=bridge, pending=_Pending(dict(DRIVE_40, reason="fwd")))
    loop._tick()                      # driving
    pending.clear()                   # deliberation finished -> idle
    for _ in range(5):
        loop._tick()
    # The stop on the driving->idle transition is sent (it was dropped
    # before #184); the later idle ticks are silent.
    assert bridge.sent == [{"cmd": "drive", "speed": 40, "steer": 0}, IDLE_CMD]


def test_quiet_idle_then_drive_then_idle_stops_again():
    bridge = FakeBridge()
    loop, pending = _tick_loop(bridge=bridge)
    loop._tick()                      # first idle -> one stop
    loop._tick()                      # quiet
    pending.value = dict(DRIVE_40, reason="fwd")
    loop._tick()                      # driving
    pending.clear()
    loop._tick()                      # idle again -> stop again
    loop._tick()                      # quiet
    assert bridge.sent == [IDLE_CMD, DRIVE_40, IDLE_CMD]


def test_quiet_obstacle_stop_is_sent_every_tick():
    bridge = FakeBridge()
    localai = FakeLocalAI({"ok": True, "detections": [det("person", IMG_W / 2, 400)]})
    loop, _ = _tick_loop(keepalive=False, enabled=True, localai=localai, bridge=bridge)
    for _ in range(3):
        loop._tick()
    assert bridge.sent == [IDLE_CMD, IDLE_CMD, IDLE_CMD]
    assert loop.last_result["reason"] == "stop: person in lane"


def test_quiet_pending_stop_is_sent_every_tick():
    bridge = FakeBridge()
    loop, _ = _tick_loop(bridge=bridge,
                         pending=_Pending({"cmd": "drive", "speed": 0, "steer": 0,
                                           "reason": "hold"}))
    for _ in range(3):
        loop._tick()
    assert bridge.sent == [IDLE_CMD, IDLE_CMD, IDLE_CMD]


def test_quiet_unconfirmed_idle_stop_is_retried_until_confirmed():
    bridge = FakeBridge(result={"ok": False, "error": "bridge timeout"})
    loop, _ = _tick_loop(bridge=bridge)
    loop._tick()
    loop._tick()
    assert bridge.sent == [IDLE_CMD, IDLE_CMD]   # not marked as stopped
    bridge.result = {"ok": True}
    loop._tick()                                  # confirmed now
    loop._tick()                                  # quiet
    assert bridge.sent == [IDLE_CMD, IDLE_CMD, IDLE_CMD]


def test_quiet_unconfirmed_drive_then_idle_still_sends_stop():
    bridge = FakeBridge(result={"ok": False, "error": "link down"})
    loop, pending = _tick_loop(bridge=bridge, pending=_Pending(dict(DRIVE_40, reason="fwd")))
    loop._tick()                      # drive not confirmed
    pending.clear()
    loop._tick()                      # idle: the stop must still go out
    assert bridge.sent == [DRIVE_40, IDLE_CMD]


def test_quiet_invariant4_stop_then_idle_sends_no_extra_stop():
    bridge = FakeBridge()
    grabber = FakeGrabber(None)
    loop, pending = _tick_loop(bridge=bridge, grabber=grabber)
    loop._tick()                      # no frame -> invariant-4 stop (always sent)
    assert bridge.sent == [IDLE_CMD]
    grabber.frame = _frame()
    loop._tick()                      # idle, already stopped -> nothing
    assert bridge.sent == [IDLE_CMD]
    # ...but a later drive followed by idle does stop again.
    pending.value = dict(DRIVE_40, reason="fwd")
    loop._tick()
    pending.clear()
    loop._tick()
    assert bridge.sent == [IDLE_CMD, DRIVE_40, IDLE_CMD]


def test_quiet_pan_resets_idle_state():
    bridge = FakeBridge()
    pan = {"cmd": "pan", "pan": 90, "tilt": None, "reason": "look"}  # Action shape
    loop, pending = _tick_loop(bridge=bridge, pending=_Pending())
    loop._tick()                      # idle stop
    pending.value = pan
    loop._tick()                      # pan (non-stop) resets the state
    pending.clear()
    loop._tick()                      # idle again -> stop again
    assert bridge.sent == [IDLE_CMD, {"cmd": "pan", "angle": 90}, IDLE_CMD]


def test_keepalive_on_sends_stop_every_idle_tick():
    bridge = FakeBridge()
    loop, _ = _tick_loop(keepalive=True, bridge=bridge)
    for _ in range(3):
        loop._tick()
    assert bridge.sent == [IDLE_CMD, IDLE_CMD, IDLE_CMD]


def test_loop_stop_always_sends_final_idle():
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(None), FakeLocalAI({"ok": True, "detections": []}),
                      controller(), bridge, hz=100)
    loop.start()
    loop.stop()
    assert IDLE_CMD in bridge.sent
    assert bridge.sent[-1] == IDLE_CMD


def test_loop_stop_without_start_sends_idle():
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(None), FakeLocalAI({"ok": True, "detections": []}),
                      controller(), bridge, hz=100)
    loop.stop()
    assert bridge.sent == [IDLE_CMD]


def test_frame_to_b64_roundtrip_and_none():
    assert frame_to_b64(None) is None
    b = frame_to_b64(np.zeros((4, 4, 3), dtype=np.uint8))
    assert isinstance(b, str) and len(b) > 0
    import base64
    raw = base64.b64decode(b)
    assert raw[:3] == b"\xff\xd8\xff"  # JPEG magic


# ===========================================================================
# Config — the new reflex keys (A1/A2/A3/A4) load and coerce correctly
# ===========================================================================

def test_reflex_config_defaults():
    from brain.config import BrainConfig
    c = BrainConfig()
    assert c.reflex_obstacle_enabled is False          # A2: off until depth (T15)
    assert c.reflex_steer_around == 60                 # A3
    assert c.reflex_arc_speed == 40                    # #105: arc speed (configurable)
    assert c.reflex_lane_half_width == 0.30            # A2
    assert c.reflex_min_bottom_ratio == 0.70           # A2
    assert "person" in c.reflex_block_classes          # A1


def test_reflex_config_yaml_overrides(tmp_path):
    from brain.config import load_config
    y = tmp_path / "brain.yaml"
    y.write_text(
        "reflex_obstacle_enabled: true\n"
        "reflex_steer_around: 40\n"
        "reflex_arc_speed: 20\n"
        "reflex_block_classes: [person, cat]\n"
    )
    c = load_config(path=y, env={})
    assert c.reflex_obstacle_enabled is True
    assert c.reflex_steer_around == 40
    assert c.reflex_arc_speed == 20
    assert c.reflex_block_classes == ("person", "cat")


def test_reflex_block_classes_env_string(tmp_path):
    from brain.config import load_config
    y = tmp_path / "brain.yaml"
    y.write_text("vlm_model: m\n")
    c = load_config(path=y, env={"TANKIE_REFLEX_BLOCK_CLASSES": "person, car, dog"})
    assert c.reflex_block_classes == ("person", "car", "dog")


def test_reflex_obstacle_enabled_env_bool(tmp_path):
    from brain.config import load_config
    y = tmp_path / "brain.yaml"
    y.write_text("vlm_model: m\n")
    c = load_config(path=y, env={"TANKIE_REFLEX_OBSTACLE_ENABLED": "true"})
    assert c.reflex_obstacle_enabled is True
    c2 = load_config(path=y, env={"TANKIE_REFLEX_OBSTACLE_ENABLED": "off"})
    assert c2.reflex_obstacle_enabled is False


def test_reflex_idle_keepalive_default_and_shipped_yaml():
    from brain.config import BrainConfig, default_config_path, load_config
    assert BrainConfig().reflex_idle_keepalive is True   # default unchanged
    # the shipped conf/brain.yaml sets the key (and keeps the default)
    assert load_config(path=default_config_path(), env={}).reflex_idle_keepalive is True


def test_reflex_idle_keepalive_yaml_and_env(tmp_path):
    from brain.config import load_config
    y = tmp_path / "brain.yaml"
    y.write_text("reflex_idle_keepalive: false\n")
    assert load_config(path=y, env={}).reflex_idle_keepalive is False
    y2 = tmp_path / "brain2.yaml"
    y2.write_text("vlm_model: m\n")
    c = load_config(path=y2, env={"TANKIE_REFLEX_IDLE_KEEPALIVE": "false"})
    assert c.reflex_idle_keepalive is False
    c2 = load_config(path=y2, env={"TANKIE_REFLEX_IDLE_KEEPALIVE": "on"})
    assert c2.reflex_idle_keepalive is True
    # env wins over yaml
    c3 = load_config(path=y, env={"TANKIE_REFLEX_IDLE_KEEPALIVE": "1"})
    assert c3.reflex_idle_keepalive is True


# ===========================================================================
# #101 — consume-once: one-shot pan/tilt are applied once, then cleared
# ===========================================================================

def test_loop_pending_pan_consumed_once():
    """#101: a one-shot pan is applied once, then the slot is cleared.

    The reflex loop sends the pan command, clears the pending slot (via
    ``pending_clear``), and does NOT re-send the pan on subsequent ticks.
    """
    from brain.pending_action import PendingAction

    bridge = FakeBridge()
    pa = PendingAction()
    pa.set({"intent": "go_to", "cmd": "pan", "pan": 45, "reason": "look left"})
    loop = ReflexLoop(
        FakeGrabber(_frame()),
        FakeLocalAI({"ok": True, "detections": []}),
        controller(), bridge,
        pending_action=pa.get,
        pending_clear=pa.clear,
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: len(bridge.sent) >= 3)
        # The pan was sent exactly once (then the slot was cleared).
        pans = [c for c in bridge.sent if c.get("cmd") == "pan"]
        assert len(pans) == 1
        assert pans[0] == {"cmd": "pan", "angle": 45}
        # The slot must be empty after consumption.
        assert pa.get() is None
    finally:
        loop.stop()


def test_loop_pending_tilt_consumed_once():
    """#101: a one-shot tilt is applied once, then the slot is cleared."""
    from brain.pending_action import PendingAction

    bridge = FakeBridge()
    pa = PendingAction()
    pa.set({"intent": "go_to", "cmd": "tilt", "tilt": 120, "reason": "look up"})
    loop = ReflexLoop(
        FakeGrabber(_frame()),
        FakeLocalAI({"ok": True, "detections": []}),
        controller(), bridge,
        pending_action=pa.get,
        pending_clear=pa.clear,
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: len(bridge.sent) >= 3)
        tilts = [c for c in bridge.sent if c.get("cmd") == "tilt"]
        assert len(tilts) == 1
        assert tilts[0] == {"cmd": "tilt", "angle": 120}
        assert pa.get() is None
    finally:
        loop.stop()


def test_loop_pending_drive_not_cleared_by_reflex():
    """#101: drive is a *level* command — the reflex loop does NOT clear it.

    A pending drive stays in force (re-sent each tick) until the deliberation
    loop clears the slot when the task ends. The reflex loop only consumes
    one-shot pan/tilt.
    """
    from brain.pending_action import PendingAction

    bridge = FakeBridge()
    pa = PendingAction()
    pa.set({"intent": "go_to", "cmd": "drive", "speed": 25, "steer": 0})
    loop = ReflexLoop(
        FakeGrabber(_frame()),
        FakeLocalAI({"ok": True, "detections": []}),
        controller(), bridge,
        pending_action=pa.get,
        pending_clear=pa.clear,
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: len(bridge.sent) >= 2)
        # The drive keeps being sent (a level command, not consumed once).
        drives = [c for c in bridge.sent
                  if c.get("cmd") == "drive" and c.get("speed") == 25]
        assert len(drives) >= 2
        # The slot was NOT cleared by the reflex loop.
        assert pa.get() is not None
    finally:
        loop.stop()


# ---------------------------------------------------------------------------
# issue #164 -- avoid needless work and fail safe on a bad pan/tilt value
# ---------------------------------------------------------------------------

def _spy_encoder(monkeypatch):
    """Replace ``frame_to_b64`` in the reflex module with a call recorder."""
    import brain.reflex as reflex_mod

    calls = []
    real = reflex_mod.frame_to_b64

    def spy(frame):
        calls.append(frame)
        return real(frame)

    monkeypatch.setattr(reflex_mod, "frame_to_b64", spy)
    return calls


def test_tick_disabled_never_encodes_frame(monkeypatch):
    """#164: with obstacle avoidance off, no JPEG is encoded (nobody uses it)."""
    calls = _spy_encoder(monkeypatch)
    bridge = FakeBridge()
    localai = FakeLocalAI({"ok": True, "detections": []})
    loop = ReflexLoop(
        FakeGrabber(_frame()), localai, controller(enabled=False), bridge,
        pending_action=lambda: {"cmd": "drive", "speed": 20, "steer": 0},
        hz=100,
    )
    for _ in range(5):
        loop._tick()
    assert calls == []  # the encoder was never called
    assert localai.calls == []  # and detect() was not either
    assert bridge.sent[-1] == {"cmd": "drive", "speed": 20, "steer": 0}


def test_tick_enabled_encodes_frame_once_for_detect(monkeypatch):
    """#164: with obstacle avoidance on, the frame is encoded for detect()."""
    calls = _spy_encoder(monkeypatch)
    localai = FakeLocalAI({"ok": True, "detections": []})
    loop = ReflexLoop(
        FakeGrabber(_frame()), localai, controller(enabled=True), FakeBridge(),
        hz=100,
    )
    loop._tick()
    assert len(calls) == 1
    assert len(localai.calls) == 1
    assert localai.calls[0][0]  # a non-empty base64 JPEG was sent


def test_tick_no_frame_does_not_encode_and_stops(monkeypatch):
    """#164: the None check comes first -- no encode attempt, and a stop."""
    calls = _spy_encoder(monkeypatch)
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(None), FakeLocalAI({"ok": True}),
                      controller(enabled=False), bridge, hz=100)
    loop._tick()
    assert calls == []
    assert bridge.sent == [IDLE_CMD]


def test_tick_enabled_unencodable_frame_stops(monkeypatch):
    """Invariant 4 kept: enabled + frame that cannot be encoded => stop."""
    import brain.reflex as reflex_mod

    monkeypatch.setattr(reflex_mod, "frame_to_b64", lambda frame: None)
    localai = FakeLocalAI({"ok": True, "detections": []})
    bridge = FakeBridge()
    loop = ReflexLoop(FakeGrabber(_frame()), localai, controller(enabled=True),
                      bridge, hz=100)
    loop._tick()
    assert localai.calls == []
    assert bridge.sent == [IDLE_CMD]


class _Slot:
    """A one-slot pending action with a real clear (like PendingAction)."""

    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def clear(self):
        self.value = None


@pytest.mark.parametrize("bad", [None, "abc"])
def test_tick_pending_pan_bad_value_is_one_shot_noop(bad):
    """#164: a pan with no usable angle must not raise, is consumed (the
    slot is cleared, a one-shot no-op), and sends neither a pan nor a stop."""
    slot = _Slot({"cmd": "pan", "pan": bad})
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), FakeLocalAI({"ok": True, "detections": []}),
        controller(), bridge,
        pending_action=slot.get,
        pending_clear=slot.clear,
        hz=100,
    )
    loop._tick()  # must not raise
    assert slot.get() is None  # consumed
    assert bridge.sent == []  # no pan, and no spurious stop
    assert loop.stops_sent == 0


@pytest.mark.parametrize("key", ["pan", "tilt"])
def test_tick_next_tick_after_none_angle_is_normal(key):
    """#164: after a None-angle pan/tilt tick, the next tick behaves as with
    an empty slot: it sends the idle (drive 0 0 keep-alive) as usual."""
    slot = _Slot({"cmd": key, key: None})
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), FakeLocalAI({"ok": True, "detections": []}),
        controller(), bridge,
        pending_action=slot.get,
        pending_clear=slot.clear,
        hz=100,
    )
    loop._tick()  # invalid one-shot: consumed, nothing sent
    assert bridge.sent == []
    loop._tick()  # empty slot: normal idle
    assert bridge.sent == [IDLE_CMD]


def test_loop_thread_none_angle_does_not_stall():
    """#164: through the thread, a None-angle pan is consumed once and the
    loop keeps ticking (it does not stall or send a stop per tick)."""
    slot = _Slot({"cmd": "pan", "pan": None})
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), FakeLocalAI({"ok": True, "detections": []}),
        controller(), bridge,
        pending_action=slot.get,
        pending_clear=slot.clear,
        hz=100,
    )
    loop.start()
    try:
        assert _wait_until(lambda: loop.ticks >= 3)
        assert _wait_until(lambda: bridge.sent)  # the loop is not stalled
    finally:
        loop.stop()
    assert slot.get() is None
    # Only the normal idle keep-alive (empty slot) is sent: the invalid pan
    # itself sent nothing, and no fallback stop was counted for it.
    assert all(c == IDLE_CMD for c in bridge.sent)
    assert loop.stops_sent == 1  # only stop()'s final idle goes through _send_idle


def test_tick_valid_pan_still_sent_and_consumed():
    """#164 regression guard: a valid pan is still applied and cleared."""
    cleared = []
    bridge = FakeBridge()
    loop = ReflexLoop(
        FakeGrabber(_frame()), FakeLocalAI({"ok": True, "detections": []}),
        controller(), bridge,
        pending_action=lambda: {"cmd": "pan", "pan": "45"},
        pending_clear=lambda: cleared.append(True),
        hz=100,
    )
    loop._tick()
    assert bridge.sent == [{"cmd": "pan", "angle": 45}]
    assert cleared == [True]


def test_to_bridge_cmd_pan_without_angle_is_none():
    c = controller()
    r = c.decide([], IMG_W, IMG_H, pending={"cmd": "pan", "pan": None})
    assert r.cmd == "pan"
    assert c.to_bridge_cmd(r, {"cmd": "pan", "pan": None}) is None
    assert c.to_bridge_cmd(r, {"cmd": "pan"}) is None
    assert c.to_bridge_cmd(r, {"cmd": "pan", "pan": "x"}) is None


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan"), "abc", [1], {}])
def test_angle_never_raises_on_bad_values(bad):
    """#164: non-integer / non-finite angles are "no angle", never an error."""
    from brain.reflex import _angle

    assert _angle({"pan": bad}, "pan") is None
    assert _angle({}, "pan") is None  # missing key: deliberate no-op (no 90)
    assert _angle(None, "pan") is None
