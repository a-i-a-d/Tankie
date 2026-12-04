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
#   On the ESP every such line calls tank.setSpeed(0), overriding the
#   joystick's drive.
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


def wire(obj):
    """The command as the ESP sees it, without the request id (issue #137).

    Client `drive` lines now carry an integer "id"; keep-alive lines do not.
    Equality checks compare wire(...) so they test the command, not the id.
    """
    return {k: v for k, v in obj.items() if k != "id"}


def has_int_id(obj):
    cid = obj.get("id")
    return isinstance(cid, int) and not isinstance(cid, bool)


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
    # Issue #193: src-less commands count as cli. Maintenance mode is on so
    # they pass the gate; AI-source tests switch the modes explicitly.
    cfg["maintenance_start"] = True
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
check([wire(d) for d in lines] == [{"cmd": "drive", "speed": 0, "steer": 0}],
      "exactly one drive 0 0 written (dispatch only, no keep-alive): %r" % lines)
check(len(lines) == 1 and has_int_id(lines[0]),
      "the client drive 0 0 line carries an int id: %r" % lines)

# --- K2: drive 40 0 -> keep-alive continues ----------------------------------
print("K2: non-zero drive -> keep-alive continues")
b = make_bridge()
reset_sent()
b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})
run_writer_for(b, WINDOW_S)
lines = drive_lines()
check(len(lines) >= 3,
      "non-zero drive is re-sent by keep-alive (%d drive lines)" % len(lines))
check(has_int_id(lines[0]),
      "the client drive line (first) carries an int id: %r" % lines[:1])
check(all(wire(d) == {"cmd": "drive", "speed": 40, "steer": 0} for d in lines),
      "every keep-alive line is the non-zero drive: %r" % lines[:3])
check(all("id" not in d for d in lines[1:]),
      "keep-alive lines carry no id: %r" % lines[1:3])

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
check(wire(lines[zero_index - 1]) == {"cmd": "drive", "speed": 0, "steer": 0},
      "zero drive is the last line written by dispatch: %r" % lines[:zero_index])
check(has_int_id(lines[zero_index - 1]),
      "the zero drive line carries an int id: %r" % lines[zero_index - 1])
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
check(wire(lines[n_before - 1]) == {"cmd": "drive", "speed": 0, "steer": 0},
      "zero drive written at the switch point: %r" % lines[n_before - 1:n_before])
check(all("id" not in d for d in lines[1:n_before - 1]),
      "keep-alive lines between the two client drives carry no id")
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
check(k6_lines and wire(k6_lines[-1]) == {"cmd": "drive", "speed": 0, "steer": 0},
      "last drive line written is 0 0 (no stale 30 after it): %r" % k6_lines)
check(k6_lines and has_int_id(k6_lines[-1]) and "id" not in k6_lines[0],
      "client zero drive carries an int id; the gated keep-alive line carries none")
with b._active_drive_lock:
    check(b._active_drive is None,
          "_active_drive is None after the zero dispatch: %r" % b._active_drive)

# --- K7: #137 ack correlation vs. the #138 zero drive ------------------------
# A client `drive 0 0` waits for the ack of ITS id. A keep-alive ack (no id)
# must not confirm it; only the ack echoing the id does. Every wait is an
# Event or a bounded join; ack_timeout_ms is large only as a hang guard.
print("K7: id-less keep-alive ack does not confirm a client drive; the id-echo ack does")
b = make_bridge(ack_timeout_ms=5000)
reset_sent()
first_drive = {}
first_drive_evt = threading.Event()
orig_send_k7 = b._send_line


def record_k7(obj):
    ok = orig_send_k7(obj)
    if obj.get("cmd") == "drive" and "id" in obj and not first_drive_evt.is_set():
        first_drive["line"] = obj
        first_drive_evt.set()
    return ok


b._send_line = record_k7
k7_result = {}
k7_disp = threading.Thread(
    target=lambda: k7_result.update(r=b._dispatch({"cmd": "drive", "speed": 0, "steer": 0})),
    name="k7-dispatch", daemon=True)
k7_disp.start()
check(first_drive_evt.wait(timeout=5), "dispatch wrote its client drive 0 0 (with an id)")
cid = first_drive.get("line", {}).get("id")
check(has_int_id(first_drive.get("line", {})), "client drive id is an int: %r" % cid)

b._on_ack({"type": "ack", "seq": 41})  # keep-alive ack: no id
k7_disp.join(timeout=0.3)
check(k7_disp.is_alive() and "r" not in k7_result,
      "id-less keep-alive ack did NOT confirm the client drive (still waiting)")

b._on_ack({"type": "ack", "seq": 42, "id": cid})  # the ack for this id
k7_disp.join(timeout=5.0)
check(not k7_disp.is_alive(), "hang guard: dispatch returned after its id-echo ack")
r7 = k7_result.get("r") or {}
check(r7.get("ok") is True and r7.get("seq") == 42,
      "result is ok:true with the id-echo ack's seq 42: %r" % r7)
with b._active_drive_lock:
    check(b._active_drive is None,
          "_active_drive is None after the zero drive (K7): %r" % b._active_drive)

# Writer loop running afterwards: it must not re-send anything. The check
# counts real writer iterations (a hook on _check_command_timeout), so it
# waits for >= 3 ticks instead of sleeping.
drives_before_writer = len(drive_lines())
writer_ticks = {"n": 0}
three_ticks = threading.Event()
orig_cto_k7 = b._check_command_timeout


def counting_cto():
    orig_cto_k7()
    writer_ticks["n"] += 1
    if writer_ticks["n"] >= 3:
        three_ticks.set()


b._check_command_timeout = counting_cto
k7_writer = threading.Thread(target=b._writer_loop, name="k7-writer", daemon=True)
k7_writer.start()
check(three_ticks.wait(timeout=5), "writer loop ran >= 3 ticks after the zero drive")
b._stop.set()
k7_writer.join(timeout=5.0)
check(not k7_writer.is_alive(), "writer thread exited after stop (K7)")
check(len(drive_lines()) == drives_before_writer,
      "no keep-alive drive line written after the zero drive (K7): %r"
      % drive_lines()[drives_before_writer:])

# --- K8: a failed client drive write does not leak its waiter ----------------
# _send_cmd lets a write exception propagate (no try in it); the socket layer
# (_handle_client) logs it and closes the connection without a reply. The
# drive path must behave the same way and clean up after itself.
print("K8: a raising _send_line during a client drive leaves no waiter and no held lock")
b = make_bridge()
reset_sent()


def boom(obj):
    raise OSError("serial write failed (K8)")


b._send_line = boom
raised_drive = raised_cmd = None
try:
    b._dispatch({"cmd": "drive", "speed": 30, "steer": 0})
except OSError as e:
    raised_drive = e
try:
    b._send_cmd("pan", {"cmd": "pan", "angle": 90}, "ui",
                 {"cmd": "pan", "angle": 90})
except OSError as e:
    raised_cmd = e
check(raised_drive is not None,
      "drive: OSError propagates out of _dispatch (as _send_cmd does: %s)" % raised_drive)
check(raised_cmd is not None,
      "reference: _send_cmd('pan') also propagates OSError: %s" % raised_cmd)
with b._ack_lock:
    pending_left = dict(b._pending)
check(pending_left == {}, "no waiter leaked into _pending: %r" % pending_left)
acquired = b._active_drive_lock.acquire(timeout=1.0)
check(acquired, "_active_drive_lock is not left held after the failed drive")
if acquired:
    b._active_drive_lock.release()

# --- K9: the drive ack wait runs OUTSIDE _active_drive_lock -----------------
# If the ack wait were inside the lock, a drive would hold it for up to
# ack_timeout_ms while the ESP is silent, blocking the keep-alive and
# _check_command_timeout. Here no ack arrives until the test has tried to take
# the lock: correct code frees it immediately, so acquire() succeeds while the
# dispatch is still waiting. The ack is always sent before the thread is
# joined, so nothing is left hanging if a check fails.
print("K9: the drive ack wait runs outside _active_drive_lock")
b = make_bridge(ack_timeout_ms=5000)
reset_sent()
k9_line = {}
k9_line_evt = threading.Event()
orig_send_k9 = b._send_line


def record_k9(obj):
    ok = orig_send_k9(obj)
    if obj.get("cmd") == "drive" and "id" in obj and not k9_line_evt.is_set():
        k9_line["line"] = obj
        k9_line_evt.set()
    return ok


b._send_line = record_k9
k9_result = {}
k9_disp = threading.Thread(
    target=lambda: k9_result.update(r=b._dispatch({"cmd": "drive", "speed": 30, "steer": 0})),
    name="k9-dispatch", daemon=True)
k9_disp.start()
try:
    check(k9_line_evt.wait(timeout=5), "dispatch wrote its client drive (with an id)")
    alive_before = k9_disp.is_alive()
    got_lock = b._active_drive_lock.acquire(timeout=1.0)
    alive_during = k9_disp.is_alive()
    if got_lock:
        b._active_drive_lock.release()
    check(alive_before and alive_during,
          "dispatch is still waiting for its ack while the lock is tested")
    check(got_lock,
          "_active_drive_lock is free while a drive awaits its ack (ack wait is outside the lock)")
finally:
    # Always answer the ack so the dispatch thread finishes, whatever the checks did.
    b._on_ack({"type": "ack", "seq": 51, "id": k9_line.get("line", {}).get("id")})
    k9_disp.join(timeout=5.0)
check(not k9_disp.is_alive(), "hang guard: dispatch returned after its ack")
r9 = k9_result.get("r") or {}
check(r9.get("ok") is True and r9.get("seq") == 51,
      "drive result is ok:true with the ack's seq 51: %r" % r9)

print()
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge keep-alive (issue #138) checks passed")
