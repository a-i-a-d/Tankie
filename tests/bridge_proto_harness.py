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
#
# Every wait is an Event or a bounded join; nothing sleeps for correctness.
#
# Usage: python3 tests/bridge_proto_harness.py
import atexit
import importlib.util
import logging
import os
import shutil
import sys
import tempfile
import threading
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
    t = threading.Thread(target=b._reader_loop, daemon=True)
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

print()
mod.log.removeHandler(logcap)
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge proto (issue #200, #144) checks passed")
