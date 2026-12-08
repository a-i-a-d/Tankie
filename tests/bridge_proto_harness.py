#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py — issue #200 (proto 2),
# issue #144 (protocol version check).
#
# Stubs the third-party deps (serial, yaml), then loads the REAL bridge.py.
# The hello goes through the REAL _reader_loop / _read_line / _extract_json
# path (a fake serial port feeds the raw bytes), and the commands go through
# the REAL _dispatch.
#
#   Rule: the ESP's hello must report proto == EXPECTED_PROTO (2). On a
#   mismatch or a missing proto the bridge logs an error, publishes
#   proto_ok false and refuses motion (drive != 0, pan, tilt, pan-rel,
#   tilt-rel, center, sweep) with code "proto". A zero drive (a stop), stop
#   and state still work. Before the first hello motion is not blocked.
#
# Scenarios covered:
#   P1. hello proto 2 (behind a garbage prefix, as after an ESP reset) ->
#       proto_ok true, state.json proto=2, motion accepted
#   P2. hello proto 1 -> error logged, proto_ok false, every motion command
#       refused (code "proto", nothing written), zero drive/stop/state allowed
#   P3. hello without proto, or with a non-integer proto -> same as P2
#   P4. before any hello: proto and proto_ok are null, motion is accepted
#   P5. a drive running when a mismatched hello arrives is cleared and one
#       stop is written; the keep-alive does not resend it
#   P6. recovery: proto 1 then proto 2 -> motion accepted again
#   P7. refusal applies to every source (ui, cli with maintenance, brain)
#   P8. set_stream is never written, not even when the ESP sends a state
#       line carrying a stream_url (the removed stream push)
#   P9. start(): no stream thread, no stream push code, no stream config keys
#   P10. the watchdog health check still works without the stream thread
#   P11. start() writes exactly one {"cmd":"hello"} (issue #212)
#   P12. no hello within HELLO_RETRY_S -> one retry, none before the window,
#        never a second one
#   P13. no retry once a hello arrived (a proto-1 or no-proto hello counts)
#   P14. the REAL _writer_loop sends the single retry on its own
#   P15. after a bridge restart with the ESP still running (no reboot): the
#        new bridge requests hello and learns the proto from the reply
#   P16. a mismatched hello whose state write raises still sends the stop,
#        keeps the reader thread alive and applies a later hello
#   P17. a mismatched hello that arrives while a dispatcher holds
#        _active_drive_lock waits for it, then clears the drive and stops
#
# Every wait is an Event or a bounded join; nothing sleeps for correctness.
#
# Usage: python3 tests/bridge_proto_harness.py
import atexit
import importlib.util
import json
import logging
import os
import shutil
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

sandbox = tempfile.mkdtemp(prefix="tankie_bridge_proto_")
atexit.register(shutil.rmtree, sandbox, True)
_n = {"bridge": 0}


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


logcap = LogCapture()
mod.log.addHandler(logcap)
mod.log.setLevel(logging.DEBUG)


def make_bridge(**overrides):
    """A bridge whose serial writes are captured in b.sent. Every command the
    ESP would accept is acked at once, echoing its id."""
    _n["bridge"] += 1
    cfg = dict(mod.DEFAULTS)
    cfg["state_file"] = os.path.join(sandbox, "state-%d.json" % _n["bridge"])
    cfg["socket_path"] = os.path.join(sandbox, "bridge.sock")
    cfg["ack_timeout_ms"] = 2000
    cfg.update(overrides)
    b = mod.Bridge(cfg)
    b.sent = []

    def capture(obj):
        b.sent.append(obj)
        if "id" in obj:
            b._on_ack({"seq": 1, "id": obj["id"]})
        return True

    b._send_line = capture
    return b


class FakeSerial:
    """Serves the given bytes, then waits for the bridge to stop. Once stop is
    set it returns a newline, so _read_line returns and _reader_loop exits."""

    def __init__(self, data, stop_event):
        self.buf = bytearray(data)
        self.stop_event = stop_event

    @property
    def in_waiting(self):
        # bytes currently available to read (models pyserial's in_waiting)
        return len(self.buf)

    def read(self, n=1):
        if self.buf:
            out = bytes(self.buf[:n])
            del self.buf[:n]
            return out
        if self.stop_event.is_set():
            return b"\n"
        threading.Event().wait(0.001)
        return b""

    def write(self, data):
        return len(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass

    def close(self):
        pass


def feed(b, data, timeout_s=5.0):
    """Run the REAL _reader_loop over `data` and wait until one hello has been
    handled. Returns True if the hello was seen in time."""
    seen = threading.Event()
    orig = b._on_hello

    def on_hello(msg):
        orig(msg)
        seen.set()

    b._on_hello = on_hello
    b._serial = FakeSerial(data, b._stop)
    # The class method, not b._reader_loop: start_stubbed() may replace the
    # instance attribute with a stub.
    t = threading.Thread(target=lambda: mod.Bridge._reader_loop(b), daemon=True)
    t.start()
    ok = seen.wait(timeout_s)
    b._stop.set()
    t.join(timeout_s)
    b._stop.clear()
    b._on_hello = orig
    return ok


def pget(b, name):
    """An attribute of the bridge under test, or a sentinel when the bridge
    does not have it (the original bridge.py has no protocol state)."""
    return getattr(b, name, "<missing>")


def wire(obj):
    return {k: v for k, v in obj.items() if k != "id"}


def set_stream_writes(b):
    return [o for o in b.sent if o.get("cmd") == "set_stream"]


MOTION = [
    ("drive", {"cmd": "drive", "speed": 40, "steer": 0}),
    ("pan", {"cmd": "pan", "angle": 45}),
    ("tilt", {"cmd": "tilt", "angle": 45}),
    ("pan-rel", {"cmd": "pan-rel", "delta": 5}),
    ("tilt-rel", {"cmd": "tilt-rel", "delta": -5}),
    ("center", {"cmd": "center"}),
    ("sweep", {"cmd": "sweep", "axis": "pan", "from": 0, "to": 180, "steps": 4}),
]

HELLO_2 = b'\x00\xff\xfe{"type":"hello","proto":2,"fw":"v0.1-serial"}\n'
HELLO_1 = b'{"type":"hello","proto":1,"fw":"v0.1-serial"}\n'
HELLO_NOPROTO = b'{"type":"hello","fw":"v0.1-serial"}\n'
HELLO_STR = b'{"type":"hello","proto":"2","fw":"v0.1-serial"}\n'
STATE_WITH_STREAM = (b'{"type":"state","seq":9,"battery":7.4,"stream_url":'
                     b'"http://192.168.1.42:8889/cam/"}\n')


def mismatch_logged(b):
    return any(r.levelno == logging.ERROR and "protocol mismatch" in r.getMessage()
               for r in logcap.records)


# --- P1: hello proto 2 -------------------------------------------------------
print("P1: hello proto 2 (after garbage) -> proto_ok true; motion accepted")
b = make_bridge()
check(feed(b, HELLO_2), "hello handled by the real reader loop")
check(pget(b, "_proto") == 2 and pget(b, "_proto_ok") is True,
      "bridge state: proto=2 proto_ok=True")
st = b.state.read()
check(st.get("proto") == 2 and st.get("proto_ok") is True,
      "state published: proto=%r proto_ok=%r" % (st.get("proto"), st.get("proto_ok")))
res = b._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(res.get("ok") is True, "drive 40 accepted: %r" % res)
res = b._dispatch({"cmd": "pan", "angle": 45, "src": "ui"})
check(res.get("ok") is True, "pan accepted: %r" % res)
check(not mismatch_logged(b), "no protocol mismatch error on a matching hello")

# --- P2: hello proto 1 -------------------------------------------------------
print("P2: hello proto 1 -> error logged, proto_ok false, motion refused")
b = make_bridge()
check(feed(b, HELLO_1), "hello handled")
check(pget(b, "_proto") == 1 and pget(b, "_proto_ok") is False,
      "bridge state: proto=1 proto_ok=False")
check(mismatch_logged(b), "an ERROR 'protocol mismatch' record was logged")
st = b.state.read()
check(st.get("proto") == 1 and st.get("proto_ok") is False,
      "state published: proto=%r proto_ok=%r" % (st.get("proto"), st.get("proto_ok")))
for name, cmd in MOTION:
    before = len(b.sent)
    res = b._dispatch(dict(cmd, src="ui"))
    check(res.get("ok") is False and res.get("code") == "proto"
          and "proto" in res.get("error", ""),
          "%s refused with code=proto: %r" % (name, res))
    check(len(b.sent) == before, "%s writes nothing to the ESP" % name)
res = b._dispatch({"cmd": "drive", "speed": 0, "steer": 0, "src": "ui"})
check(res.get("ok") is True, "zero drive (a stop) still accepted: %r" % res)
res = b._dispatch({"cmd": "stop", "src": "ui"})
check(res.get("ok") is True, "stop still accepted: %r" % res)
res = b._dispatch({"cmd": "state", "src": "brain"})
check(res.get("proto_ok") is False and res.get("proto") == 1,
      "state still answered; carries proto_ok false: %r" % {k: res.get(k) for k in ("proto", "proto_ok")})

# --- P3: missing or non-integer proto ----------------------------------------
print("P3: hello without proto, or with a string proto -> treated as a mismatch")
for label, line in (("missing", HELLO_NOPROTO), ("string \"2\"", HELLO_STR)):
    b = make_bridge()
    check(feed(b, line), "%s: hello handled" % label)
    check(pget(b, "_proto") is None and pget(b, "_proto_ok") is False,
          "%s: proto unknown, proto_ok False" % label)
    check(mismatch_logged(b), "%s: error logged" % label)
    res = b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "ui"})
    check(res.get("code") == "proto", "%s: drive refused: %r" % (label, res))

# --- P4: before any hello -----------------------------------------------------
print("P4: before the first hello proto is unknown and motion is not blocked")
b = make_bridge()
st = b.state.read()
check(st.get("proto") is None and st.get("proto_ok") is None,
      "initial state: proto=None proto_ok=None")
res = b._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(res.get("ok") is True, "drive accepted before any hello: %r" % res)

# --- P5: a running drive is cleared by a mismatched hello --------------------
print("P5: a mismatched hello clears the running drive and sends one stop")
b = make_bridge()
b._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(b._active_drive is not None, "precondition: a drive is active")
check(feed(b, HELLO_1), "mismatched hello handled")
check(b._active_drive is None, "active drive cleared")
check(b.sent and wire(b.sent[-1]) == {"cmd": "stop"},
      "last write is one stop: %r" % b.sent[-1:])
n = len(b.sent)
# the keep-alive reads _active_drive under the same lock: nothing to resend
with b._active_drive_lock:
    drive = dict(b._active_drive) if b._active_drive else None
check(drive is None and len(b.sent) == n, "no keep-alive drive after the mismatch")

# --- P6: recovery -------------------------------------------------------------
print("P6: a later matching hello re-enables motion")
b = make_bridge()
feed(b, HELLO_1)
feed(b, HELLO_2)
check(pget(b, "_proto_ok") is True and b.state.read().get("proto_ok") is True,
      "proto 1 then proto 2: proto_ok back to True")
res = b._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(res.get("ok") is True, "drive accepted after recovery: %r" % res)

# --- P7: every source is refused ----------------------------------------------
print("P7: on a mismatch every source is refused for motion")
b = make_bridge()
b._dispatch({"cmd": "maintenance", "enabled": True, "src": "ui"})
feed(b, HELLO_1)
# human drive/camera mode: ui and cli (maintenance on) own the controls
for src in ("ui", "cli"):
    res = b._dispatch({"cmd": "drive", "speed": 20, "steer": 0, "src": src})
    check(res.get("code") == "proto", "human mode: drive from src=%s refused: %r" % (src, res))
    res = b._dispatch({"cmd": "pan", "angle": 30, "src": src})
    check(res.get("code") == "proto", "human mode: pan from src=%s refused: %r" % (src, res))
# ai drive/camera mode: brain and ai own the controls
b._dispatch({"cmd": "control", "drive": "ai", "camera": "ai", "src": "ui"})
for src in ("brain", "ai"):
    res = b._dispatch({"cmd": "drive", "speed": 20, "steer": 0, "src": src})
    check(res.get("code") == "proto", "ai mode: drive from src=%s refused: %r" % (src, res))
    res = b._dispatch({"cmd": "pan", "angle": 30, "src": src})
    check(res.get("code") == "proto", "ai mode: pan from src=%s refused: %r" % (src, res))

# --- P8: set_stream is never written ------------------------------------------
print("P8: no set_stream line is ever written, even if the ESP reports a stream_url")
b = make_bridge()
check(feed(b, HELLO_2 + STATE_WITH_STREAM), "hello + state handled")
b._dispatch({"cmd": "drive", "speed": 10, "steer": 0, "src": "ui"})
b._dispatch({"cmd": "drive", "speed": 0, "steer": 0, "src": "ui"})
check(set_stream_writes(b) == [], "set_stream writes: %r" % set_stream_writes(b))
check(all(o.get("cmd") != "set_stream" for o in b.sent),
      "no set_stream in any write: %r" % [wire(o) for o in b.sent])
check(b.state.read().get("last_state", {}).get("stream_url") ==
      "http://192.168.1.42:8889/cam/", "the state broadcast is still stored as last_state")

# --- P9: start() has no stream thread; no stream code or keys ----------------
print("P9: start() creates no stream thread; the stream push code and keys are gone")
b = make_bridge()
b._open_serial = lambda: None
b._create_socket = lambda: None
b._reader_loop = lambda: b._stop.wait()
b._writer_loop = lambda: b._stop.wait()
b._socket_loop = lambda: b._stop.wait()
b.start()
check(not hasattr(b, "_stream_thread"), "no _stream_thread attribute after start()")
check(not hasattr(mod.Bridge, "_stream_loop") and not hasattr(mod.Bridge, "_push_stream")
      and not hasattr(mod.Bridge, "_maybe_rearm_stream"),
      "no stream loop / push / re-arm methods on Bridge")
check(not hasattr(mod, "detect_lan_ip"), "no detect_lan_ip in bridge.py")
check("stream_port" not in mod.DEFAULTS and "stream_path" not in mod.DEFAULTS,
      "no stream_port / stream_path in DEFAULTS")

# --- P10: watchdog health check without the stream thread --------------------
print("P10: the watchdog health check still checks the reader and socket threads")
check(pget(b, "_watchdog_healthy")() is True,
      "healthy with the reader and socket threads alive")
dead = threading.Thread(target=lambda: None)
dead.start()
dead.join()
saved = b._reader_thread
b._reader_thread = dead
check(b._watchdog_healthy() is False, "unhealthy when the reader thread is dead")
b._reader_thread = saved
saved = b._socket_thread
b._socket_thread = dead
check(b._watchdog_healthy() is False, "unhealthy when the socket thread is dead")
b._socket_thread = saved
check(b._watchdog_healthy() is True, "healthy again once both are alive")
b.stop()

def start_stubbed(b, writer_real=False):
    """start() with serial/socket stubs; the reader and socket loops only wait
    for stop. The writer loop is the REAL one when writer_real is set."""
    b._open_serial = lambda: None
    b._create_socket = lambda: None
    b._reader_loop = lambda: b._stop.wait()
    b._socket_loop = lambda: b._stop.wait()
    if not writer_real:
        b._writer_loop = lambda: b._stop.wait()
    b.start()


def hello_writes(b):
    return [o for o in b.sent if o.get("cmd") == "hello"]


def run_reader(b, data, n_hellos, timeout_s=5.0):
    """Run the REAL _reader_loop over `data` until n_hellos hello messages have
    been handled (or raised). Returns (done, reader_alive_at_nth_hello).
    Each hello is counted even if _on_hello raises, so a dead reader shows up
    as done == False instead of hanging the test."""
    done = threading.Event()
    count = [0]
    alive = [None]
    orig = b._on_hello

    def on_hello(msg):
        try:
            orig(msg)
        finally:
            count[0] += 1
            if count[0] == n_hellos:
                alive[0] = t.is_alive()
                done.set()

    b._on_hello = on_hello
    b._serial = FakeSerial(data, b._stop)
    t = threading.Thread(target=lambda: mod.Bridge._reader_loop(b), daemon=True)
    t.start()
    ok = done.wait(timeout_s)
    b._stop.set()
    t.join(timeout_s)
    b._stop.clear()
    b._on_hello = orig
    return ok, alive[0]


# --- P11: start() requests hello once --------------------------------------------
print("P11: start() writes exactly one {\"cmd\":\"hello\"} request (no id)")
b = make_bridge()
check(hello_writes(b) == [], "no hello request before start()")
start_stubbed(b)
check([wire(o) for o in hello_writes(b)] == [{"cmd": "hello"}] and len(b.sent) == 1,
      "start() wrote exactly one hello request: %r" % b.sent)
check(pget(b, "_proto_ok") is None, "still unknown right after the request")
b.stop()

# --- P12: one retry after HELLO_RETRY_S, never more --------------------------------
print("P12: no hello within HELLO_RETRY_S -> one retry; none before the window")
b = make_bridge()
start_stubbed(b)
t0 = b._hello_requested_at
check(t0 is not None and mod.Bridge.HELLO_RETRY_S == 3.0,
      "request time recorded; retry window is 3 s")
b._maybe_retry_hello(t0 + 2.9)
check(len(hello_writes(b)) == 1, "no retry at 2.9 s: %d request(s)" % len(hello_writes(b)))
b._maybe_retry_hello(t0 + 3.0)
check(len(hello_writes(b)) == 2, "one retry at 3.0 s: %d request(s)" % len(hello_writes(b)))
check(wire(hello_writes(b)[-1]) == {"cmd": "hello"}, "the retry is a plain hello request")
b._maybe_retry_hello(t0 + 60.0)
b._maybe_retry_hello(t0 + 120.0)
check(len(hello_writes(b)) == 2, "no further retries after the first: %d" % len(hello_writes(b)))
b.stop()

# --- P13: no retry once a hello arrived ---------------------------------------------
print("P13: a hello (any proto, even a bad one) cancels the retry")
for label, line in (("proto 2", HELLO_2), ("proto 1", HELLO_1), ("no proto", HELLO_NOPROTO)):
    b = make_bridge()
    start_stubbed(b)
    check(feed(b, line), "%s: hello handled" % label)
    b._maybe_retry_hello(b._hello_requested_at + 100.0)
    check(len(hello_writes(b)) == 1, "%s: no retry after a hello: %d request(s)"
          % (label, len(hello_writes(b))))
    b.stop()

# --- P14: the real writer loop sends the retry by itself -----------------------------
print("P14: the REAL _writer_loop re-sends the request once when no hello comes")
b = make_bridge(keepalive_ms=5)
b._hello_retry_s = 0.05
retried = threading.Event()
orig_send = b._send_line


def send_and_watch(obj):
    ok = orig_send(obj)
    if obj.get("cmd") == "hello" and len(hello_writes(b)) == 2:
        retried.set()
    return ok


b._send_line = send_and_watch
start_stubbed(b, writer_real=True)
check(retried.wait(5.0), "writer loop sent the retry request")
b._stop.set()
b._writer_thread.join(5.0)
check(not b._writer_thread.is_alive(), "writer loop stopped")
check(len(hello_writes(b)) == 2, "exactly two requests in total: %d" % len(hello_writes(b)))
b.stop()

# --- P15: restart with the ESP still running ---------------------------------------
print("P15: a restarted bridge (ESP not rebooted) requests hello and learns the proto")
b1 = make_bridge()
start_stubbed(b1)
check(feed(b1, HELLO_2), "first bridge: ESP hello proto 2 handled")
b1.stop()
b2 = make_bridge()          # the restart: a new instance, the ESP keeps running
start_stubbed(b2)
check(len(hello_writes(b2)) == 1, "restarted bridge requested hello")
check(pget(b2, "_proto_ok") is None and b2.state.read().get("proto_ok") is None,
      "before the reply: proto unknown")
check(feed(b2, HELLO_2), "the ESP answers the request with hello proto 2")
check(pget(b2, "_proto") == 2 and pget(b2, "_proto_ok") is True,
      "restarted bridge learned proto=2")
st = b2.state.read()
check(st.get("proto") == 2 and st.get("proto_ok") is True, "state: proto=2 proto_ok=True")
res = b2._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(res.get("ok") is True, "motion accepted after the restart: %r" % res)
b2.stop()
b3 = make_bridge()          # the restart again, and the ESP answers with proto 1
start_stubbed(b3)
check(feed(b3, HELLO_1), "restarted bridge: ESP hello proto 1 handled")
res = b3._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(res.get("code") == "proto", "restart + proto 1: motion refused: %r" % res)
b3.stop()
b4 = make_bridge()          # firmware without the command: no reply at all
start_stubbed(b4)
res = b4._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(res.get("ok") is True and pget(b4, "_proto_ok") is None,
      "no reply (old firmware): proto unknown, motion still allowed (no fail-closed)")
b4.stop()

# --- P16: a state write that raises does not skip the stop or kill the reader ----
print("P16: mismatched hello + failing state write: stop sent, reader alive, recovers")
b = make_bridge()
b._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
check(b._active_drive is not None, "precondition: a drive is active")
real_update = b.state.update
failures_left = [1]


def failing_update(**kwargs):
    if failures_left[0] > 0:
        failures_left[0] -= 1
        raise OSError("read-only state file")
    return real_update(**kwargs)


b.state.update = failing_update
done, alive = run_reader(b, HELLO_1 + HELLO_2, 2)
check(alive is True, "reader thread alive after the mismatched hello's state write failed")
check(done, "the hello after the failed write was handled by the reader")
stops = [wire(o) for o in b.sent if o.get("cmd") == "stop"]
check(stops == [{"cmd": "stop"}], "exactly one stop sent for the mismatch: %r" % stops)
check(b._active_drive is None, "active drive cleared")
check(any(r.levelno == logging.ERROR and "state write after hello failed" in r.getMessage()
          for r in logcap.records), "the state write failure was logged")
check(pget(b, "_proto_ok") is True, "later proto 2 hello applied: proto_ok True")
check(b.state.read().get("proto_ok") is True, "later hello published to the state")

# --- P17: mismatched hello waits for a dispatcher holding _active_drive_lock ---
print("P17: a dispatcher mid-send holds _active_drive_lock; the reader waits, then stops")
b = make_bridge()
b._dispatch({"cmd": "drive", "speed": 40, "steer": 0, "src": "ui"})
b.sent.clear()
b._active_drive_lock.acquire()
done = threading.Event()
result = {}


def reader_run():
    result["ok"], result["alive"] = run_reader(b, HELLO_1, 1)
    done.set()


rt = threading.Thread(target=reader_run, daemon=True)
rt.start()
blocked = not done.wait(0.2)        # bounded: the reader must not get past the lock
b._active_drive_lock.release()
check(blocked, "the reader waits while the dispatcher holds the lock")
check(done.wait(5.0) and result.get("ok"), "after release the mismatched hello is handled")
rt.join(5.0)
check([wire(o) for o in b.sent] == [{"cmd": "stop"}],
      "one stop after the mismatch: %r" % [wire(o) for o in b.sent])
check(b._active_drive is None, "active drive cleared")

# --- P18: a serial read failure triggers a reopen with backoff (issue #161) -
print("P18: a serial read failure triggers a reopen (issue #161)")


class RaisingSerial:
    """Fails on the first serial access (a serial read failure), then reports
    nothing waiting so the reader loop exits cleanly on stop."""

    def __init__(self, stop_event):
        self.stop_event = stop_event
        self.raised = False

    @property
    def in_waiting(self):
        if not self.raised:
            self.raised = True
            raise OSError("simulated serial read failure")
        return 0

    def read(self, n=1):
        if not self.raised:
            self.raised = True
            raise OSError("simulated serial read failure")
        self.stop_event.wait()
        return b"\n"

    def write(self, data):
        return len(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass

    def close(self):
        pass


# P18a: the read fails, the reopen succeeds at once -> link_up restored and a
# hello re-requested (the ESP may have rebooted, so the proto is re-learned).
b = make_bridge()
connect_calls = {"n": 0}
reopen_seen = threading.Event()


def ok_connect():
    connect_calls["n"] += 1
    reopen_seen.set()
    return True


b._connect_serial = ok_connect
b._serial = RaisingSerial(b._stop)
t = threading.Thread(target=lambda: mod.Bridge._reader_loop(b), daemon=True)
t.start()
ok = reopen_seen.wait(5.0)
# Simulate the ESP's hello response arriving after the reconnect. link_up is
# now set by _on_hello (not the reopen path), so a dead ESP (port open but no
# hello) would not report link-up (issue #161 review).
b._on_hello({"proto": mod.EXPECTED_PROTO, "fw": "test"})
b._stop.set()
t.join(5.0)
b._stop.clear()
check(ok and connect_calls["n"] >= 1,
      "P18a reopen attempted after the read failure (connect called %d)" % connect_calls["n"])
check(b.state.read().get("link_up") is True, "P18a link_up restored to true after the hello ack")
check(any(o.get("cmd") == "hello" for o in b.sent),
      "P18a a hello request was re-sent after the reopen")

# P18b: the first reconnect fails, the second succeeds -> the backoff retried.
b = make_bridge()
connect_calls = {"n": 0}


def flaky_connect():
    connect_calls["n"] += 1
    return connect_calls["n"] >= 2  # first attempt fails, the second succeeds


b._connect_serial = flaky_connect
b._serial = RaisingSerial(b._stop)
t = threading.Thread(target=lambda: mod.Bridge._reader_loop(b), daemon=True)
t.start()
# Wait for the backoff retry to succeed (the 2nd connect call).
deadline = time.monotonic() + 10.0
while connect_calls["n"] < 2 and time.monotonic() < deadline:
    time.sleep(0.05)
# Simulate the ESP's hello response after the successful reconnect (link_up is
# set by _on_hello, not the reopen path -- issue #161 review).
b._on_hello({"proto": mod.EXPECTED_PROTO, "fw": "test"})
b._stop.set()
t.join(5.0)
b._stop.clear()
check(connect_calls["n"] >= 2,
      "P18b the reopen retried after a failed connect (connect called %d)" % connect_calls["n"])
check(b.state.read().get("link_up") is True, "P18b link_up restored after the hello ack")

# --- P19: one chunk carrying two lines yields both (issue #161) -------------
print("P19: a single read chunk carrying two lines yields both (issue #161)")
b = make_bridge()
states = []
orig_on_state = b._on_state


def on_state_spy(msg):
    states.append(msg)
    orig_on_state(msg)


b._on_state = on_state_spy
data = b'{"type":"state","seq":5}\n{"type":"state","seq":6}\n'
b._serial = FakeSerial(data, b._stop)
t = threading.Thread(target=lambda: mod.Bridge._reader_loop(b), daemon=True)
t.start()
deadline = time.monotonic() + 5.0
while len(states) < 2 and time.monotonic() < deadline:
    time.sleep(0.01)
b._stop.set()
t.join(5.0)
b._stop.clear()
b._on_state = orig_on_state
check(len(states) >= 2, "P19 both lines from one chunk were handled (got %d)" % len(states))
if len(states) >= 2:
    check(states[0].get("seq") == 5 and states[1].get("seq") == 6,
          "P19 the two lines parsed in order: %r" % [s.get("seq") for s in states])

# --- P20: a socket line over the cap is rejected (issue #161) ---------------
print("P20: a socket line over 8 KiB is rejected and the connection closed (issue #161)")


class FakeSocket:
    def __init__(self, data):
        self.buf = bytearray(data)
        self.sent = b""
        self.closed = False
        self.timeout = None

    def settimeout(self, t):
        self.timeout = t

    def recv(self, n=1):
        if self.buf:
            out = bytes(self.buf[:n])
            del self.buf[:n]
            return out
        return b""

    def sendall(self, data):
        self.sent += data

    def close(self):
        self.closed = True


b = make_bridge()
fake = FakeSocket(b"A" * 9000)  # over the 8192 cap, no newline
b._handle_client(fake)
check(fake.closed, "P20 the connection is closed after the oversized line")
check(b'line too long' in fake.sent, "P20 the oversized line is rejected: %r" % fake.sent[:60])

# a normal command still works (no regression)
fake2 = FakeSocket(b'{"cmd":"state"}\n')
b._handle_client(fake2)
check(fake2.closed, "P20 a normal command closes the connection")
try:
    resp = json.loads(fake2.sent.decode().strip())
    check(isinstance(resp, dict) and "link_up" in resp,
          "P20 a normal command returns the state JSON: %r" % resp)
except Exception as e:
    check(False, "P20 a normal command returns JSON (%s): %r" % (e, fake2.sent[:60]))

# --- P21: a short line is returned promptly (no 100 ms read regression) -----
print("P21: a short line is returned promptly (issue #161 review)")


class PromptSerial:
    """Models pyserial: read(n) blocks ~100 ms when n exceeds the bytes
    available (the old ser.read(256) cost on a short line). in_waiting reports
    the available count so the bridge can read only that and avoid the block."""

    def __init__(self, line, stop_event):
        self.buf = bytearray(line)
        self.stop_event = stop_event

    @property
    def in_waiting(self):
        return len(self.buf)

    def read(self, n=1):
        avail = len(self.buf)
        if avail:
            take = min(n, avail)
            out = bytes(self.buf[:take])
            del self.buf[:take]
            if n > avail:  # caller asked for more than is here -> pyserial waits
                self.stop_event.wait(0.1)
            return out
        if self.stop_event.wait(0.1):
            return b"\n"
        return b""

    def write(self, data):
        return len(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass

    def close(self):
        pass


b = make_bridge()
states = []
orig_on_state = b._on_state


def on_state_spy(msg):
    states.append(msg)
    orig_on_state(msg)


b._on_state = on_state_spy
short_line = b'{"type":"state","seq":42}\n'  # 30 bytes, well under 256
b._serial = PromptSerial(short_line, b._stop)
t = threading.Thread(target=lambda: mod.Bridge._reader_loop(b), daemon=True)
t0 = time.monotonic()
t.start()
deadline = time.monotonic() + 5.0
while not states and time.monotonic() < deadline:
    time.sleep(0.005)
elapsed_ms = (time.monotonic() - t0) * 1000.0
b._stop.set()
t.join(5.0)
b._stop.clear()
b._on_state = orig_on_state
check(bool(states), "P21 the short line was handled")
check(elapsed_ms < 50, "P21 the short line was returned promptly (%.0f ms)" % elapsed_ms)
check(not t.is_alive(), "P21 the reader thread exited cleanly on stop (quiet-link exit)")

# --- P22: the real _connect_serial swaps the handle and resets _rx_buf ------
print("P22: the real _connect_serial closes the old handle and resets _rx_buf (issue #161 review)")
b = make_bridge()
closed = {"old": False, "new": False}


class TrackSerial:
    def __init__(self, tag):
        self.tag = tag

    def reset_input_buffer(self):
        pass

    def close(self):
        closed[self.tag] = True

    def write(self, data):
        return len(data)

    def flush(self):
        pass

    @property
    def in_waiting(self):
        return 0

    def read(self, n=1):
        return b""


old_handle = TrackSerial("old")
new_handle = TrackSerial("new")
b._serial = old_handle
b._rx_buf = b"stale"
port_path = os.path.join(sandbox, "ttyFAKE")
open(port_path, "w").close()
b.cfg["serial_port"] = port_path
b.cfg["baud"] = 921600
orig_serial = mod.serial.Serial
mod.serial.Serial = lambda port, baud, timeout=0.1: new_handle
try:
    ok = b._connect_serial()
finally:
    mod.serial.Serial = orig_serial
check(ok, "P22 _connect_serial succeeded with the mocked port")
check(b._serial is new_handle, "P22 the new handle is now active")
check(closed["old"], "P22 the previous handle was closed")
check(b._rx_buf == b"", "P22 _rx_buf was reset on reconnect")

# --- P23: a stalled socket client is timed out at the total deadline --------
print("P23: a stalled socket client is timed out at the total deadline (issue #161 review)")


class StallingSocket:
    """recv() blocks for ``block_s`` (longer than the deadline) then returns
    one byte -- models a client that stalls just past the timeout."""

    def __init__(self, block_s):
        self.block_s = block_s
        self.sent = b""
        self.closed = False
        self._served = False

    def settimeout(self, t):
        pass

    def recv(self, n=1):
        if not self._served:
            self._served = True
            time.sleep(self.block_s)
            return b"x"
        return b""

    def sendall(self, data):
        self.sent += data

    def close(self):
        self.closed = True


# shorten the deadline so the test is fast (_handle_client reads mod.SOCKET_TIMEOUT_S)
orig_timeout = mod.SOCKET_TIMEOUT_S
mod.SOCKET_TIMEOUT_S = 0.3
try:
    b = make_bridge()
    stall = StallingSocket(block_s=0.6)  # longer than the 0.3 s deadline
    b._handle_client(stall)
finally:
    mod.SOCKET_TIMEOUT_S = orig_timeout
check(b'{"error":"timeout"}' in stall.sent, "P23 the stalled client is timed out: %r" % stall.sent[:60])
check(stall.closed, "P23 the connection is closed after the timeout")

# --- P24: a serial line over 1024 bytes with no newline is bounded ----------
print("P24: a serial line over 1024 bytes with no newline is bounded (issue #161 review)")
b = make_bridge()
b._serial = FakeSerial(b"A" * 2000, b._stop)  # 2000 bytes, no newline
line = b._read_line()
check(isinstance(line, str) and len(line) == 1024,
      "P24 the over-long line is capped at 1024 (got %d)" % (len(line) if isinstance(line, str) else -1))
check(b._rx_buf == b"", "P24 _rx_buf is cleared after the over-long line")

print()
mod.log.removeHandler(logcap)
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge proto (issue #200, #144, #212) and IO-recovery (issue #161) checks passed")
