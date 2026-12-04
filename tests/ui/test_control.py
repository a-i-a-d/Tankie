"""Control tab WebSocket: driver/watcher, keep-alive, heartbeat, STOP (issue #198).

A fake bridge (Unix socket, records every command with its arrival time) stands
in for ``serial_bridge``. Intervals are injected small (see ``FAST``), and waits
are bounded polls, so the tests are quick without fixed sleeps.
"""

import asyncio
import base64
import contextlib
import json
import os
import shutil
import socketserver
import tempfile
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ui.app import create_app
from ui.config import UIConfig
from ui.control import ControlHub, ControlTiming

DEFAULT_AUTH = {"Authorization": "Basic " + base64.b64encode(b"Tankie:Tankie").decode("ascii")}
FAST = ControlTiming(tick_s=0.05, keepalive_s=0.2, heartbeat_timeout_s=1.0, state_poll_s=0.5)


class FakeBridge:
    """Answers one JSON line per connection, like the bridge's socket loop."""

    def __init__(self):
        self.control = {"drive": "human", "camera": "human"}
        self.maintenance = False
        self.hold_drive_speed = None  # a drive with this speed blocks until hold_event is set
        self.down = False             # True: close without a reply, like a restarting bridge
        self.up_at = None             # set by tests when the bridge comes back
        self.hold_event = threading.Event()
        self._records = []  # (monotonic time, command dict), in arrival order
        self._lock = threading.Lock()
        self._dir = tempfile.mkdtemp(prefix="tcl", dir=tempfile.gettempdir())  # short AF_UNIX path
        self.path = os.path.join(self._dir, "bridge.sock")
        self.task_file = os.path.join(self._dir, "task.json")
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                cmd = json.loads(self.rfile.readline(65536))
                if outer.down:
                    return  # no reply: the UI sees "closed without a response"
                with outer._lock:
                    outer._records.append((time.monotonic(), cmd))
                if cmd.get("cmd") == "drive" and cmd.get("speed") == outer.hold_drive_speed:
                    outer.hold_event.wait(5)  # the drive is "in flight" until the test lets it go
                with outer._lock:
                    reply = outer._reply(cmd)
                self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self._server = Server(self.path, Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _reply(self, cmd):
        name = cmd.get("cmd")
        if name == "state":
            return {"link_up": True, "watchdog_fired": False, "battery": 7.42,
                    "control": dict(self.control), "maintenance": self.maintenance,
                    "last_state": {"battery": 7.42, "speed": 0, "steer": 0, "pan": 90, "tilt": 90}}
        if name == "control":
            for role in ("drive", "camera"):
                if role in cmd:
                    self.control[role] = cmd[role]
            return {"ok": True, "control": dict(self.control)}
        if name == "maintenance":
            self.maintenance = cmd["enabled"]
            return {"ok": True, "maintenance": self.maintenance}
        if name == "stop" and self.control["drive"] == "ai":
            # The kill switch: stop in ai mode moves drive to human.
            self.control["drive"] = "human"
            return {"ok": True, "control": dict(self.control)}
        return {"ok": True}

    def records(self):
        with self._lock:
            return list(self._records)

    def commands(self, name=None):
        return [c for _, c in self.records() if name is None or c.get("cmd") == name]

    def wait_for(self, pred, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred(self.commands()):
                return True
            time.sleep(0.01)
        return False

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        shutil.rmtree(self._dir, ignore_errors=True)


@pytest.fixture
def bridge():
    fake = FakeBridge()
    yield fake
    fake.close()


def _client(bridge, *, on_disconnect="stay_human", timing=FAST, socket_path=None, task_file=None):
    cfg = UIConfig(
        bridge_socket=socket_path or bridge.path,
        bridge_timeout_s=1.0,
        on_driver_disconnect=on_disconnect,
        task_file=task_file or bridge.task_file,
        # #210: a per-test path, never the real /run file.
        brain_state_file=os.path.join(bridge._dir, "brain_state.json"),
    )
    return TestClient(create_app(cfg, control_timing=timing))


def recv_until(ws, pred, limit=20):
    for _ in range(limit):
        msg = ws.receive_json()
        if pred(msg):
            return msg
    raise AssertionError("no matching message")


def state_of(ws):
    return recv_until(ws, lambda m: m["type"] == "state")


def is_(msg_type, **fields):
    return lambda m: m.get("type") == msg_type and all(m.get(k) == v for k, v in fields.items())


def drives(bridge):
    return [(c["speed"], c["steer"]) for c in bridge.commands("drive")]


# --- auth and origin ----------------------------------------------------------

def test_control_socket_rejects_missing_credentials(bridge):
    with _client(bridge) as c:
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect("/ws/control"):
                pass
    assert exc.value.code == 1008


def test_control_socket_rejects_wrong_password(bridge):
    bad = {"Authorization": "Basic " + base64.b64encode(b"Tankie:nope").decode("ascii")}
    with _client(bridge) as c:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/control", headers=bad):
                pass


def test_control_socket_rejects_cross_origin_even_with_credentials(bridge):
    # A page on another site must not reuse the browser's cached login.
    headers = dict(DEFAULT_AUTH, Origin="http://evil.example")
    with _client(bridge) as c:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/control", headers=headers):
                pass
    assert bridge.commands() == []


def test_control_socket_accepts_same_origin_and_pushes_state(bridge):
    headers = dict(DEFAULT_AUTH, Origin="http://testserver")
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=headers) as ws:
            msg = state_of(ws)
    assert msg["role"] == "watcher" and msg["driver"] == "none"


# --- state push --------------------------------------------------------------

def test_state_push_includes_bridge_state_and_brain_task(bridge):
    with open(bridge.task_file, "w") as f:
        f.write('{"task": "drive to the red box", "updated_at": "x"}')
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            msg = state_of(ws)
    assert msg["bridge"]["battery"] == 7.42
    assert msg["bridge"]["last_state"]["pan"] == 90
    assert msg["bridge"]["control"] == {"drive": "human", "camera": "human"}
    # #210: the brain object also carries the live state (absent here: stale).
    assert msg["brain"]["task"] == "drive to the red box"
    assert msg["brain"]["stale"] is True
    assert bridge.commands("state")[0] == {"cmd": "state", "src": "ui"}


def test_bridge_down_is_reported_not_raised(bridge):
    with _client(bridge, socket_path=os.path.join(bridge._dir, "missing.sock")) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            msg = state_of(ws)
            ws.send_json({"type": "control", "drive": "ai"})
            err = recv_until(ws, is_("error"))
    assert msg["bridge"] is None and msg["bridge_error"]
    assert err["code"] == "bridge"


# --- driver and watcher ------------------------------------------------------

def test_first_drive_while_human_makes_the_driver(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 50, "steer": 0})
            msg = recv_until(ws, lambda m: m["type"] == "state" and m["role"] == "driver")
    assert msg["driver"] == "you"
    assert bridge.wait_for(lambda cmds: any(c.get("speed") == 50 for c in cmds))
    assert bridge.commands("drive")[-1] == {"cmd": "drive", "speed": 50, "steer": 0, "src": "ui"}


def test_switching_drive_to_human_makes_the_driver(bridge):
    bridge.control["drive"] = "ai"
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "control", "drive": "human"})
            msg = recv_until(ws, lambda m: m["type"] == "state" and m["driver"] == "you")
    assert msg["role"] == "driver"
    assert bridge.commands("control")[-1] == {"cmd": "control", "drive": "human", "src": "ui"}


def test_watcher_drive_is_not_forwarded(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as driver:
            driver.send_json({"type": "drive", "speed": 10, "steer": 0})
            state_of(driver)
            driver.send_json({"type": "center"})  # the driver also takes the camera
            assert bridge.wait_for(lambda cmds: any(x.get("cmd") == "center" for x in cmds))
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as watcher:
                watcher.send_json({"type": "drive", "speed": 80, "steer": 0})
                err = recv_until(watcher, is_("error"))
                assert err["code"] == "not_driver"
                watcher.send_json({"type": "pan", "angle": 120})
                assert recv_until(watcher, is_("error"))["code"] == "not_camera_operator"
                watcher.send_json({"type": "center"})
                assert recv_until(watcher, is_("error"))["code"] == "not_camera_operator"
                msg = state_of(watcher)
    assert msg["driver"] == "other" and msg["role"] == "watcher"
    assert msg["camera_operator"] == "other" and msg["camera_role"] == "watcher"
    assert 80 not in [s for s, _ in drives(bridge)]
    assert bridge.commands("pan") == []
    assert len(bridge.commands("center")) == 1


def test_take_over_moves_the_driver_and_stops_the_old_one(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as first:
            first.send_json({"type": "drive", "speed": 30, "steer": 0})
            state_of(first)
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as second:
                second.send_json({"type": "take_over"})
                assert recv_until(second, is_("ok", cmd="take_over"))
                # The first tab is now a watcher: its stick is refused.
                first.send_json({"type": "drive", "speed": 40, "steer": 0})
                assert recv_until(first, is_("error"))["code"] == "not_driver"
                second.send_json({"type": "drive", "speed": 60, "steer": 0})
                assert bridge.wait_for(lambda cmds: any(x.get("speed") == 60 for x in cmds))
                first_state = recv_until(first, lambda m: m["type"] == "state" and m["driver"] == "other")
    assert first_state["role"] == "watcher"
    cmds = [c["cmd"] for c in bridge.commands()]
    assert "stop" in cmds
    assert 60 in [s for s, _ in drives(bridge)]
    assert 40 not in [s for s, _ in drives(bridge)]


def test_take_over_refused_in_ai_mode(bridge):
    bridge.control["drive"] = "ai"
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "take_over"})
            err = recv_until(ws, is_("error"))
    assert err["code"] == "mode"
    assert bridge.commands("stop") == []


# --- STOP ----------------------------------------------------------------------

def test_stop_is_forwarded_from_a_watcher_with_src_ui(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as driver:
            driver.send_json({"type": "drive", "speed": 20, "steer": 0})
            state_of(driver)
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as watcher:
                watcher.send_json({"type": "stop"})
                assert recv_until(watcher, is_("ok", cmd="stop"))
                # Checked before the driver leaves: its disconnect also sends a stop.
                assert bridge.commands("stop") == [{"cmd": "stop", "src": "ui"}]


def test_stop_latches_a_held_stick_until_it_is_released(bridge):
    # keepalive_s is huge here so only explicit sends reach the bridge.
    timing = ControlTiming(tick_s=0.05, keepalive_s=60.0, heartbeat_timeout_s=5.0, state_poll_s=0.5)
    with _client(bridge, timing=timing) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 50, "steer": 0})
            state_of(ws)
            ws.send_json({"type": "stop"})
            recv_until(ws, is_("ok", cmd="stop"))
            ws.send_json({"type": "drive", "speed": 50, "steer": 0})  # held stick, refused
            assert recv_until(ws, is_("error"))["code"] == "stopped"
            ws.send_json({"type": "drive", "speed": 0, "steer": 0})   # release re-arms
            ws.send_json({"type": "drive", "speed": 50, "steer": 0})
            msg = recv_until(ws, lambda m: m["type"] == "state" and m["stop_latched"] is False)
            assert bridge.wait_for(lambda cmds: [x.get("speed") for x in cmds if x["cmd"] == "drive"][-1:] == [50])
    assert msg["driver"] == "you"
    seq = [(x["cmd"], x.get("speed")) for x in bridge.commands() if x["cmd"] in ("stop", "drive")]
    after_stop = seq[seq.index(("stop", None)) + 1:]
    # The refused 50 never reached the bridge; the release 0 came first, then the 50.
    assert after_stop[:2] == [("drive", 0), ("drive", 50)]


def test_kill_switch_in_ai_mode_moves_drive_to_human_without_a_driver(bridge):
    bridge.control["drive"] = "ai"
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "stop"})
            recv_until(ws, is_("ok", cmd="stop"))
            msg = recv_until(ws, lambda m: m["type"] == "state" and m["bridge"]["control"]["drive"] == "human")
    assert msg["needs_takeover"] is True
    assert msg["driver"] == "none"
    assert bridge.commands("stop") == [{"cmd": "stop", "src": "ui"}]


# --- keep-alive and heartbeat ------------------------------------------------

def test_keepalive_resends_while_deflected_then_one_zero_on_release(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 50, "steer": 0})
            end = time.monotonic() + 0.9
            next_drive = time.monotonic() + 0.25
            while time.monotonic() < end:  # stick held: a drive message every 0.25 s, heartbeats between
                if time.monotonic() >= next_drive:
                    ws.send_json({"type": "drive", "speed": 50, "steer": 0})
                    next_drive += 0.25
                ws.send_json({"type": "hb"})
                time.sleep(0.05)
            ws.send_json({"type": "drive", "speed": 0, "steer": 0})
            ws.send_json({"type": "hb"})
            assert bridge.wait_for(lambda cmds: cmds and cmds[-1].get("speed") == 0)
            held_times = [t for t, cmd in bridge.records()
                          if cmd.get("cmd") == "drive" and cmd.get("speed") == 50]
            sent_before = len(bridge.commands("drive"))  # includes the release 0
            time.sleep(0.5)  # still connected, stick released: no more drives
            ws.send_json({"type": "hb"})
            time.sleep(0.05)
    assert len(held_times) >= 4
    gaps = [b - a for a, b in zip(held_times, held_times[1:])]
    assert max(gaps) < 0.35  # keep-alive period 0.2 s, well inside the 500 ms bridge timeout
    zeros = [c for c in bridge.commands("drive") if c["speed"] == 0 and c["steer"] == 0]
    assert len(zeros) == 1
    assert bridge.commands("drive")[-1] == {"cmd": "drive", "speed": 0, "steer": 0, "src": "ui"}
    assert len(bridge.commands("drive")) == sent_before


def test_heartbeat_timeout_stops_and_stays_human(bridge):
    timing = ControlTiming(tick_s=0.02, keepalive_s=0.1, heartbeat_timeout_s=0.3, state_poll_s=0.5)
    with _client(bridge, timing=timing) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 40, "steer": 0})
            msg = recv_until(ws, lambda m: m["type"] == "state" and m["needs_takeover"] is True)
    assert msg["driver"] == "none"
    assert bridge.wait_for(lambda cmds: any(c.get("cmd") == "stop" for c in cmds))
    assert bridge.commands("control") == []  # stay_human: drive mode untouched
    assert bridge.control["drive"] == "human"


# --- disconnect -------------------------------------------------------------

def test_driver_disconnect_stops_and_stays_human(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 40, "steer": 0})
            state_of(ws)
            ws.close()  # the browser goes away: a normal websocket close
            assert bridge.wait_for(lambda cmds: any(x.get("cmd") == "stop" for x in cmds))
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as other:
            msg = recv_until(other, lambda m: m["type"] == "state" and m["needs_takeover"] is True)
    assert msg["driver"] == "none"
    assert bridge.commands("stop") == [{"cmd": "stop", "src": "ui"}]
    assert bridge.commands("control") == []
    assert bridge.control["drive"] == "human"


def test_driver_disconnect_with_switch_to_ai_stops_then_hands_over(bridge):
    with _client(bridge, on_disconnect="switch_to_ai") as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 40, "steer": 0})
            state_of(ws)
            ws.close()
            assert bridge.wait_for(lambda cmds: any(x.get("cmd") == "control" for x in cmds))
    names = [x["cmd"] for x in bridge.commands() if x["cmd"] in ("drive", "stop", "control")]
    assert names[-2:] == ["stop", "control"]
    assert bridge.commands("control") == [{"cmd": "control", "drive": "ai", "src": "ui"}]
    assert bridge.control["drive"] == "ai"


# --- mode switches, maintenance, camera ---------------------------------------

def test_mode_switch_and_maintenance_are_forwarded_with_src_ui(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "control", "drive": "ai", "camera": "human"})
            recv_until(ws, is_("ok", cmd="control"))
            ws.send_json({"type": "maintenance", "enabled": True})
            recv_until(ws, is_("ok", cmd="maintenance"))
    assert bridge.commands("control") == [{"cmd": "control", "drive": "ai", "camera": "human", "src": "ui"}]
    assert bridge.commands("maintenance") == [{"cmd": "maintenance", "enabled": True, "src": "ui"}]
    assert bridge.maintenance is True


def test_pan_tilt_and_center_forwarded_from_the_camera_operator(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 5, "steer": 0})
            state_of(ws)
            ws.send_json({"type": "pan", "angle": 120})
            ws.send_json({"type": "tilt", "angle": 30})
            ws.send_json({"type": "center"})
            ws.send_json({"type": "pan", "angle": 200})
            err = recv_until(ws, is_("error"))
            assert err["code"] == "bad_request"
            assert bridge.wait_for(lambda cmds: any(x.get("cmd") == "center" for x in cmds))
    assert bridge.commands("pan") == [{"cmd": "pan", "angle": 120, "src": "ui"}]
    assert bridge.commands("tilt") == [{"cmd": "tilt", "angle": 30, "src": "ui"}]


# --- task entry ------------------------------------------------------------------

def test_task_entry_writes_the_task_file(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "task", "task": "  find the red box  "})
            ok = recv_until(ws, is_("ok", cmd="task"))
            assert ok["task"] == "find the red box"
            with open(bridge.task_file) as f:
                assert json.load(f)["task"] == "find the red box"
            ws.send_json({"type": "task", "task": None})
            recv_until(ws, is_("ok", cmd="task"))
            with open(bridge.task_file) as f:
                assert json.load(f)["task"] is None


def test_task_write_failure_is_reported(bridge):
    blocker = os.path.join(bridge._dir, "not-a-dir")
    with open(blocker, "w") as f:
        f.write("x")
    with _client(bridge, task_file=os.path.join(blocker, "task.json")) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "task", "task": "go"})
            err = recv_until(ws, is_("error"))
    assert err["code"] == "task_file"


def test_task_validation(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            for bad in ({"type": "task", "task": "x" * 2001}, {"type": "task", "task": "   "},
                        {"type": "task", "task": 5}):
                ws.send_json(bad)
                assert recv_until(ws, is_("error"))["code"] == "bad_request"
    assert not os.path.exists(bridge.task_file)


# --- input validation -----------------------------------------------------------

def test_invalid_messages_are_rejected_and_the_socket_stays_open(bridge):
    cases = [
        "not json",
        "[1, 2]",
        '{"type": 3}',
        '{"type": "warp"}',
        '{"type": "drive", "speed": "fast", "steer": 0}',
        '{"type": "drive", "speed": true, "steer": 0}',
        '{"type": "drive", "speed": 999, "steer": 0}',
        '{"type": "control", "drive": "turbo"}',
        '{"type": "control"}',
        '{"type": "maintenance", "enabled": "yes"}',
        '{"type": "pan", "angle": -1}',
        "x" * 5000,
    ]
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            for raw in cases:
                ws.send_text(raw)
                msg = recv_until(ws, is_("error"))
                assert msg["code"] == "bad_request", raw[:40]
            ws.send_bytes(b"\x00\x01")
            assert recv_until(ws, is_("error"))["code"] == "bad_request"
            ws.send_json({"type": "hb"})
            state_of(ws)  # still alive
    assert bridge.commands("drive") == [] and bridge.commands("control") == []


# --- camera operator (independent of the driver, #187) ----------------------

def test_camera_operator_pans_while_drive_is_ai_and_watchers_are_refused(bridge):
    bridge.control["drive"] = "ai"  # AI drives, a human aims the camera
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as op:
            op.send_json({"type": "pan", "angle": 120})
            msg = recv_until(op, lambda m: m["type"] == "state" and m["camera_role"] == "operator")
            assert msg["camera_operator"] == "you" and msg["role"] == "watcher"
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as other:
                other.send_json({"type": "pan", "angle": 40})
                assert recv_until(other, is_("error"))["code"] == "not_camera_operator"
                other.send_json({"type": "drive", "speed": 30, "steer": 0})
                assert recv_until(other, is_("error"))["code"] == "not_driver"
    assert bridge.commands("pan") == [{"cmd": "pan", "angle": 120, "src": "ui"}]
    assert bridge.commands("drive") == []


def test_camera_refused_while_camera_mode_is_ai(bridge):
    bridge.control["camera"] = "ai"
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "pan", "angle": 120})
            assert recv_until(ws, is_("error"))["code"] == "mode"
    assert bridge.commands("pan") == []


def test_camera_take_over_moves_the_operator_without_a_stop(bridge):
    bridge.control["drive"] = "ai"
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as first:
            first.send_json({"type": "pan", "angle": 100})
            state_of(first)
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as second:
                second.send_json({"type": "take_over_camera"})
                assert recv_until(second, is_("ok", cmd="take_over_camera"))
                first.send_json({"type": "pan", "angle": 60})
                assert recv_until(first, is_("error"))["code"] == "not_camera_operator"
                second.send_json({"type": "pan", "angle": 70})
                assert bridge.wait_for(lambda cmds: any(x.get("angle") == 70 for x in cmds))
                first_state = recv_until(first, lambda m: m["type"] == "state" and m["camera_operator"] == "other")
    assert first_state["camera_role"] == "watcher"
    assert bridge.commands("stop") == []
    assert [x["angle"] for x in bridge.commands("pan")] == [100, 70]


def test_camera_take_over_refused_while_camera_is_ai(bridge):
    bridge.control["camera"] = "ai"
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "take_over_camera"})
            assert recv_until(ws, is_("error"))["code"] == "mode"


def test_losing_the_camera_operator_frees_the_role_without_a_stop(bridge):
    bridge.control["drive"] = "ai"
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as op:
            op.send_json({"type": "pan", "angle": 90})
            state_of(op)
            op.close()
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as other:
            msg = recv_until(other, lambda m: m["type"] == "state" and m["camera_operator"] == "none")
            assert msg["role"] == "watcher"
            other.send_json({"type": "pan", "angle": 45})  # the next person claims it
            assert bridge.wait_for(lambda cmds: any(x.get("angle") == 45 for x in cmds))
    assert bridge.commands("stop") == []
    assert bridge.commands("control") == []
    assert bridge.control == {"drive": "ai", "camera": "human"}


def test_silent_camera_operator_is_freed_without_a_stop(bridge):
    timing = ControlTiming(tick_s=0.02, keepalive_s=0.1, heartbeat_timeout_s=0.3, state_poll_s=0.5)
    bridge.control["drive"] = "ai"
    with _client(bridge, timing=timing) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as op:
            op.send_json({"type": "pan", "angle": 90})
            state_of(op)
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as other:
                msg = recv_until(other, lambda m: m["type"] == "state" and m["camera_operator"] == "none")
    assert msg["camera_role"] == "watcher" or msg["camera_operator"] == "none"
    assert bridge.commands("stop") == []
    assert bridge.commands("control") == []


def test_driver_role_is_unaffected_by_camera_changes(bridge):
    with _client(bridge) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as driver:
            driver.send_json({"type": "drive", "speed": 30, "steer": 0})
            state_of(driver)
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as camera:
                camera.send_json({"type": "control", "camera": "ai"})
                recv_until(camera, is_("ok", cmd="control"))
                camera.send_json({"type": "control", "camera": "human"})
                recv_until(camera, is_("ok", cmd="control"))
                camera.send_json({"type": "pan", "angle": 75})
                recv_until(camera, lambda m: m["type"] == "state" and m["camera_operator"] == "you")
                msg = recv_until(driver, lambda m: m["type"] == "state" and m["camera_operator"] == "other")
                assert msg["driver"] == "you" and msg["role"] == "driver"
                driver.send_json({"type": "drive", "speed": 55, "steer": 0})
                assert bridge.wait_for(lambda cmds: any(x.get("speed") == 55 for x in cmds))
                camera.send_json({"type": "control", "camera": "ai"})
                recv_until(camera, is_("ok", cmd="control"))
                msg = recv_until(driver, lambda m: m["type"] == "state" and m["camera_operator"] == "none")
                assert msg["driver"] == "you"
                # Checked while the driver is still connected (its close sends a stop).
                assert bridge.commands("stop") == []  # no camera change stops the driver
    assert bridge.control["drive"] == "human"


# --- STOP ordering -----------------------------------------------------------

def test_stop_waits_for_the_drive_in_flight_and_nothing_drive_like_follows(bridge):
    # Two connections: the driver's own loop is blocked inside the drive, so the
    # STOP comes from a watcher, as it would from a second tab.
    bridge.hold_drive_speed = 50
    timing = ControlTiming(tick_s=0.02, keepalive_s=0.05, heartbeat_timeout_s=5.0, state_poll_s=0.5)
    try:
        with _client(bridge, timing=timing) as c:
            with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as driver:
                with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as watcher:
                    driver.send_json({"type": "drive", "speed": 50, "steer": 0})  # blocks in the fake
                    assert bridge.wait_for(lambda cmds: any(x.get("speed") == 50 for x in cmds))
                    watcher.send_json({"type": "stop"})
                    recv_until(watcher, lambda m: m["type"] == "state" and m["stop_latched"] is True)
                    time.sleep(0.25)  # keep-alives are due meanwhile: they must not reach the bridge
                    assert bridge.commands("stop") == []
                    assert len([x for x in bridge.commands("drive") if x["speed"] == 50]) == 1
                    bridge.hold_event.set()
                    assert bridge.wait_for(lambda cmds: any(x.get("cmd") == "stop" for x in cmds))
                    recv_until(watcher, is_("ok", cmd="stop"))
                    time.sleep(0.25)  # latched: the driver's keep-alives must stay quiet
                    motion = [(x["cmd"], x.get("speed")) for x in bridge.commands()
                              if x["cmd"] in ("drive", "stop")]
    finally:
        bridge.hold_drive_speed = None
        bridge.hold_event.set()
    # Read before the driver's close, which sends its own stop.
    stop_at = motion.index(("stop", None))
    assert motion[:stop_at] == [("drive", 50)]        # the in-flight drive finished first
    assert motion[stop_at:] == [("stop", None)]       # the stop is the last motion command


# --- keep-alive needs fresh stick input (safety, #198 review) ----------------

def _after_up(bridge):
    return [x for t, x in bridge.records()
            if x.get("cmd") == "drive" and x["speed"] != 0 and t > bridge.up_at]


def _hb_for(ws, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:  # the browser's heartbeat only
        ws.send_json({"type": "hb"})
        time.sleep(0.05)


def test_outage_with_heartbeats_only_never_resumes_the_held_drive(bridge):
    timing = ControlTiming(tick_s=0.02, keepalive_s=0.05, heartbeat_timeout_s=5.0, state_poll_s=0.2)
    with _client(bridge, timing=timing) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 200, "steer": 0})
            assert bridge.wait_for(lambda cmds: any(x.get("speed") == 200 for x in cmds))
            bridge.down = True                 # the bridge goes away with the stick held
            _hb_for(ws, 0.6)                   # no drive messages, no zero: heartbeats only
            bridge.up_at = time.monotonic()
            bridge.down = False                # the bridge is back
            _hb_for(ws, 0.8)
    assert _after_up(bridge) == []


def test_heartbeats_alone_stop_the_keep_alive_after_the_freshness_window(bridge):
    timing = ControlTiming(tick_s=0.02, keepalive_s=0.05, heartbeat_timeout_s=5.0, state_poll_s=0.5)
    with _client(bridge, timing=timing) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 120, "steer": 0})
            last_drive_msg = time.monotonic()
            _hb_for(ws, 0.9)  # the stick is gone (no more drive messages); heartbeats go on
    resends = [t for t, x in bridge.records() if x.get("cmd") == "drive" and x["speed"] == 120]
    assert len(resends) >= 2                       # the keep-alive did run while fresh
    assert max(resends) <= last_drive_msg + 0.3 + 0.15  # ...and stopped with the window


def test_release_while_the_bridge_is_down_then_recovery_sends_no_drive(bridge):
    timing = ControlTiming(tick_s=0.02, keepalive_s=0.05, heartbeat_timeout_s=5.0, state_poll_s=0.2)
    with _client(bridge, timing=timing) as c:
        with c.websocket_connect("/ws/control", headers=DEFAULT_AUTH) as ws:
            ws.send_json({"type": "drive", "speed": 200, "steer": 0})
            assert bridge.wait_for(lambda cmds: any(x.get("speed") == 200 for x in cmds))
            bridge.down = True
            ws.send_json({"type": "drive", "speed": 0, "steer": 0})  # the release
            assert recv_until(ws, is_("error", code="bridge"))
            bridge.up_at = time.monotonic()
            bridge.down = False
            _hb_for(ws, 0.5)
    assert _after_up(bridge) == []


def test_driver_loss_steps_survive_cancellation_of_the_task_that_found_it():
    # The connection whose tick noticed a silent driver is cancelled while the
    # stop is in flight. The stop and the switch_to_ai step must still complete.
    async def scenario():
        sent = []
        gate = asyncio.Event()

        async def send(cmd):
            sent.append(cmd)
            if cmd["cmd"] == "stop":
                await gate.wait()
            if cmd["cmd"] == "state":
                return {"control": {"drive": "human", "camera": "human"}, "last_state": {}}
            return {"ok": True, "control": {"drive": "ai", "camera": "human"}}

        hub = ControlHub(send=send, task_file="/nonexistent/task.json",
                         on_driver_disconnect="switch_to_ai", clock=time.monotonic)
        driver = hub.connect()
        hub._claim(driver)
        driver.last_seen = -1e9  # silent for ever
        finder = asyncio.create_task(hub.tick())
        for _ in range(300):
            if any(c["cmd"] == "stop" for c in sent):
                break
            await asyncio.sleep(0.01)
        finder.cancel()  # the connection that found the silent driver goes away
        with contextlib.suppress(asyncio.CancelledError):
            await finder
        gate.set()
        for _ in range(300):
            if any(c["cmd"] == "control" for c in sent):
                break
            await asyncio.sleep(0.01)
        return sent, hub._needs_takeover

    sent, needs_takeover = asyncio.run(scenario())
    assert [c["cmd"] for c in sent if c["cmd"] in ("stop", "control")] == ["stop", "control"]
    assert sent[-1] == {"cmd": "control", "drive": "ai", "src": "ui"}
    assert needs_takeover is False


# --- driver loss: no switch_to_ai over a driver who claimed meanwhile (#199) ----

def _lost_driver_scenario(on_disconnect, after_stop):
    """Driver goes silent; its stop is held. ``after_stop(hub)`` runs before the stop is released.

    Returns the commands the fake bridge saw, in order.
    """
    async def scenario():
        sent = []
        gate = asyncio.Event()

        async def send(cmd):
            sent.append(cmd)
            if cmd["cmd"] == "stop":
                await gate.wait()
            if cmd["cmd"] == "state":
                return {"control": {"drive": "human", "camera": "human"}, "last_state": {}}
            return {"ok": True, "control": {"drive": "ai", "camera": "human"}}

        hub = ControlHub(send=send, task_file="/nonexistent/task.json",
                         on_driver_disconnect=on_disconnect, clock=time.monotonic)
        driver = hub.connect()
        hub._claim(driver)
        driver.last_seen = -1e9  # silent for ever
        finder = asyncio.create_task(hub.tick())
        for _ in range(300):
            if any(c["cmd"] == "stop" for c in sent):
                break
            await asyncio.sleep(0.01)
        finder.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await finder
        after_stop(hub)
        gate.set()
        await asyncio.wait(list(hub._tasks), timeout=3)
        return sent

    return asyncio.run(scenario())


def test_switch_to_ai_is_skipped_when_another_driver_claimed_during_the_stop():
    def claim_other(hub):
        other = hub.connect()
        hub._claim(other)

    sent = _lost_driver_scenario("switch_to_ai", claim_other)
    assert [c["cmd"] for c in sent if c["cmd"] in ("stop", "control")] == ["stop"]


def test_switch_to_ai_still_runs_when_nobody_claimed():
    sent = _lost_driver_scenario("switch_to_ai", lambda hub: None)
    assert [c["cmd"] for c in sent if c["cmd"] in ("stop", "control")] == ["stop", "control"]


# --- shutdown: pending driver-loss tasks are sent or cancelled, never left over ---

def _hub_with_held_stop(send_gate_release_after=None):
    """A hub whose driver loss has started a stop that waits on a gate."""
    sent = []
    gate = asyncio.Event()

    async def send(cmd):
        sent.append(cmd)
        if cmd["cmd"] == "stop":
            await gate.wait()
        return {"ok": True}

    hub = ControlHub(send=send, task_file="/nonexistent/task.json",
                     on_driver_disconnect="stay_human", clock=time.monotonic)
    driver = hub.connect()
    hub._claim(driver)
    hub._lose_driver(driver, "test")
    return hub, sent, gate


def test_shutdown_lets_a_pending_loss_stop_finish_within_the_timeout():
    async def scenario():
        hub, sent, gate = _hub_with_held_stop()
        asyncio.get_running_loop().call_later(0.05, gate.set)
        await hub.shutdown(timeout_s=2.0)
        return hub, sent

    hub, sent = asyncio.run(scenario())
    assert [c["cmd"] for c in sent] == ["stop"]
    assert hub._tasks == set()


def test_shutdown_cancels_a_stuck_loss_stop_and_returns():
    async def scenario():
        hub, sent, gate = _hub_with_held_stop()
        await asyncio.wait_for(hub.shutdown(timeout_s=0.1), timeout=3)
        return hub, sent

    hub, sent = asyncio.run(scenario())
    assert [c["cmd"] for c in sent] == ["stop"]  # it was started, then cancelled
    assert hub._tasks == set()


def test_shutdown_with_nothing_pending_is_a_no_op():
    async def scenario():
        hub = ControlHub(send=None, task_file="/nonexistent/task.json",
                         on_driver_disconnect="stay_human")
        await hub.shutdown(timeout_s=0.1)
        return hub._tasks

    assert asyncio.run(scenario()) == set()


def test_app_shutdown_calls_the_hub_shutdown(monkeypatch, bridge):
    calls = []

    async def fake_shutdown(self, timeout_s=5.0):
        calls.append(self)

    monkeypatch.setattr(ControlHub, "shutdown", fake_shutdown)
    with _client(bridge) as c:
        assert c.get("/api/state", headers=DEFAULT_AUTH).status_code in (200, 503)
    assert len(calls) == 1
