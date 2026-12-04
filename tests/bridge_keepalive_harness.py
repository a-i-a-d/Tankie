#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py — issue #138.
#
# Stubs the third-party deps (serial, yaml), then loads the REAL bridge.py and
# drives the REAL _writer_loop thread (the 250 ms keep-alive) against the REAL
# _dispatch(drive) path:
#
#   Bug: after any `drive` command, including `drive 0 0` (which the brain
#   sends every idle tick), _active_drive was {speed:0, steer:0}. That is
#   truthy, so _writer_loop re-sent `drive 0 0` every keepalive tick forever.
#   On the ESP every such line calls tank.setSpeed(0), overriding the web-UI
#   joystick.
#
#   Fix: a zero drive is still sent once, but it clears _active_drive so the
#   keep-alive stops; a non-zero drive keeps its keep-alive.
#
# Scenarios covered:
#   K1. drive 0 0 alone            -> sent exactly once, then no keep-alive
#   K2. drive 40 0                 -> keep-alive re-sends continue
#   K3. drive 40 0 then drive 0 0  -> keep-alive stops after the zero drive
#   K4. drive 0 0 after an active non-zero drive (sequential): the zero is
#       the last drive line written
#   K5. drive 0 0 -> _active_drive is None (writer reads nothing to re-send)
#   K6. deterministic lock-scope check: the writer's keep-alive write is held
#       open (Event gate) while _dispatch(drive 0 0) runs on another thread.
#       The zero must wait for the keep-alive write, and both sends must
#       happen while _active_drive_lock is held by the sending thread.
#
# Usage: python3 tests/bridge_keepalive_harness.py
import importlib.util
import os
import sys
import tempfile
import threading
import time
import types

failures = []


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


class OwnerLock:
    """threading.Lock that remembers which thread holds it (test probe only).

    held_by_me() lets a stubbed _send_line assert that the bridge sends while
    holding _active_drive_lock, which is the lock scope issue #138 relies on.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._owner = None

    def acquire(self, blocking=True, timeout=-1):
        ok = self._lock.acquire(blocking, timeout)
        if ok:
            self._owner = threading.get_ident()
        return ok

    def release(self):
        self._owner = None
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()

    def held_by_me(self):
        return self._owner == threading.get_ident()


# --- stubs (must be in place before bridge.py is imported) ------------------
serial_stub = types.ModuleType("serial")
serial_stub.Serial = object
sys.modules.setdefault("serial", serial_stub)

yaml_stub = types.ModuleType("yaml")
yaml_stub.safe_load = lambda *a, **k: {}
sys.modules.setdefault("yaml", yaml_stub)

# --- load the real module ---------------------------------------------------
root = os.path.join(os.path.dirname(__file__), "..")
path = os.path.join(root, "raspberry_pi", "serial_bridge", "bridge.py")
spec = importlib.util.spec_from_file_location("bridge", path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

sandbox = tempfile.mkdtemp(prefix="tankie_bridge_keepalive_harness_")
sent = []
sent_lock = threading.Lock()

KEEPALIVE_MS = 20
WINDOW_S = 0.3  # ~15 keep-alive ticks: plenty to see a re-send storm


def make_bridge(**overrides):
    cfg = dict(mod.DEFAULTS)
    cfg["state_file"] = os.path.join(sandbox, "state.json")
    cfg["socket_path"] = os.path.join(sandbox, "bridge.sock")
    cfg["keepalive_ms"] = KEEPALIVE_MS
    cfg["ack_timeout_ms"] = 10  # no real ESP: don't wait long for an ack
    cfg["auto_profile"] = {"enabled": False}
    cfg.update(overrides)
    b = mod.Bridge(cfg)

    def capture(obj):
        with sent_lock:
            sent.append(obj)
        return True

    b._send_line = capture  # no real serial
    return b


def drive_lines():
    with sent_lock:
        return [d for d in sent if d.get("cmd") == "drive"]


def run_writer_for(b, seconds):
    """Run the REAL _writer_loop thread for `seconds`, then stop it."""
    t = threading.Thread(target=b._writer_loop, daemon=True)
    t.start()
    time.sleep(seconds)
    b._stop.set()
    t.join(timeout=2.0)
    check(not t.is_alive(), "writer thread exited after stop")


def reset_sent():
    with sent_lock:
        sent.clear()


# --- K1: drive 0 0 alone -> sent once, no keep-alive afterwards -------------
print("K1: drive 0 0 -> sent once, keep-alive stops")
b = make_bridge()
reset_sent()
b._dispatch({"cmd": "drive", "speed": 0, "steer": 0})
run_writer_for(b, WINDOW_S)
lines = drive_lines()
check(lines == [{"cmd": "drive", "speed": 0, "steer": 0}],
      "exactly one drive 0 0 written (dispatch only, no keep-alive): %r" % lines)

# --- K2: drive 40 0 -> keep-alive continues ----------------------------------
print("K2: non-zero drive -> keep-alive continues")
b = make_bridge()
reset_sent()
b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})
run_writer_for(b, WINDOW_S)
lines = drive_lines()
check(len(lines) >= 3,
      "non-zero drive is re-sent by keep-alive (%d drive lines)" % len(lines))
check(all(d == {"cmd": "drive", "speed": 40, "steer": 0} for d in lines),
      "every keep-alive line is the non-zero drive: %r" % lines[:3])

# --- K3: non-zero then zero -> keep-alive stops after the zero ---------------
print("K3: drive 40 0 then drive 0 0 -> keep-alive stops after the zero")
b = make_bridge()
reset_sent()
b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})
b._dispatch({"cmd": "drive", "speed": 0, "steer": 0})
zero_index = len(drive_lines())  # lines up to and including the zero
run_writer_for(b, WINDOW_S)
lines = drive_lines()
after = lines[zero_index:]
check(lines[zero_index - 1] == {"cmd": "drive", "speed": 0, "steer": 0},
      "zero drive is the last line written by dispatch: %r" % lines[:zero_index])
check(after == [],
      "no keep-alive line after the zero drive: %r" % after)
with b._active_drive_lock:
    check(b._active_drive is None, "active drive cleared: %r" % b._active_drive)

# --- K4: zero drive is the last drive written even when a non-zero was active
print("K4: drive 0 0 after an active non-zero drive (sequential): zero is the final write")
b = make_bridge()
reset_sent()
b._dispatch({"cmd": "drive", "speed": 30, "steer": 10})
run_writer_for(b, 0.1)  # some keep-alives of the non-zero drive
b._stop.clear()
b._dispatch({"cmd": "drive", "speed": 0, "steer": 0})
n_before = len(drive_lines())
run_writer_for(b, 0.15)
lines = drive_lines()
check(lines[n_before - 1] == {"cmd": "drive", "speed": 0, "steer": 0},
      "zero drive written at the switch point: %r" % lines[n_before - 1:n_before])
check(lines[n_before:] == [],
      "no stale non-zero keep-alive after the zero: %r" % lines[n_before:])

# --- K5: _active_drive is None after drive 0 0 ------------------------------
print("K5: drive 0 0 leaves no active drive")
b = make_bridge()
b._dispatch({"cmd": "drive", "speed": 0, "steer": 0})
with b._active_drive_lock:
    check(b._active_drive is None,
          "_active_drive is None after drive 0 0: %r" % b._active_drive)

# --- K6: zero drive vs. an in-flight keep-alive write (lock scope) ----------
# Deterministic, no timing assumptions for correctness:
#   * the writer thread's keep-alive write of the non-zero drive is held open
#     on an Event (gate) until the test releases it;
#   * _dispatch(drive 0 0) runs on another thread while the gate is closed;
#   * the test waits for that dispatch with a generous timeout. With the fix
#     it cannot finish (it needs _active_drive_lock, which the writer holds),
#     so it is still alive. If the lock scope is removed it finishes at once
#     and its zero write lands inside the keep-alive window (caught below).
#   * every hang is bounded: a stuck dispatch fails the DEADLOCK check, it
#     does not hang CI.
print("K6: zero drive dispatched during an in-flight keep-alive write waits for it")
b = make_bridge()
b._active_drive_lock = OwnerLock()
reset_sent()
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0})  # main thread, not gated
reset_sent()

gate = {
    "armed": True,
    "in_progress": False,
    "timed_out": False,
    "writer_holds_lock": None,
    "dispatch_holds_lock": None,
    "zero_during_keepalive": False,
    "entered": threading.Event(),
    "release": threading.Event(),
}


def gated_send(obj):
    is_drive_cmd = obj.get("cmd") == "drive"
    is_zero = is_drive_cmd and obj.get("speed") == 0 and obj.get("steer") == 0
    if (gate["armed"] and threading.current_thread().name == "k6-writer"
            and is_drive_cmd and not is_zero):
        gate["armed"] = False
        gate["writer_holds_lock"] = b._active_drive_lock.held_by_me()
        gate["in_progress"] = True
        gate["entered"].set()
        if not gate["release"].wait(timeout=5):
            gate["timed_out"] = True
        with sent_lock:
            sent.append(obj)
        gate["in_progress"] = False
        return True
    if is_zero:
        gate["dispatch_holds_lock"] = b._active_drive_lock.held_by_me()
        if gate["in_progress"]:
            gate["zero_during_keepalive"] = True
    with sent_lock:
        sent.append(obj)
    return True


b._send_line = gated_send
writer = threading.Thread(target=b._writer_loop, name="k6-writer", daemon=True)
writer.start()
entered = gate["entered"].wait(timeout=5)
check(entered, "writer thread reached its keep-alive send of the non-zero drive")

disp_out = {}


def do_zero():
    disp_out["result"] = b._dispatch({"cmd": "drive", "speed": 0, "steer": 0})


disp = threading.Thread(target=do_zero, name="k6-dispatch", daemon=True)
disp.start()
disp.join(timeout=1.0)
blocked_while_gated = disp.is_alive()  # with the fix: waiting on the lock
gate["release"].set()
disp.join(timeout=5.0)
check(not disp.is_alive(),
      "DEADLOCK guard: _dispatch(drive 0 0) returned after the keep-alive write was released")
b._stop.set()
writer.join(timeout=5.0)
check(not writer.is_alive(), "writer thread exited after stop (no hang)")

check(not gate["timed_out"], "test released the keep-alive gate (it was not left closed)")
check(gate["writer_holds_lock"] is True,
      "writer holds _active_drive_lock while sending its keep-alive drive")
check(gate["dispatch_holds_lock"] is True,
      "_dispatch holds _active_drive_lock while sending its zero drive")
check(not gate["zero_during_keepalive"],
      "zero drive was NOT written while the keep-alive write was in flight")
check(blocked_while_gated,
      "_dispatch(drive 0 0) waited for the in-flight keep-alive write")
with sent_lock:
    k6_lines = [d for d in sent if d.get("cmd") == "drive"]
check(k6_lines and k6_lines[-1] == {"cmd": "drive", "speed": 0, "steer": 0},
      "last drive line written is 0 0 (no stale 30 after it): %r" % k6_lines)
with b._active_drive_lock:
    check(b._active_drive is None,
          "_active_drive is None after the zero dispatch: %r" % b._active_drive)

print()
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge keep-alive (issue #138) checks passed")
