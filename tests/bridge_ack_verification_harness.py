#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py — issue #106.
#
# The bridge used to return {"ok": true} as soon as the bytes hit the serial
# buffer (fire-and-forget): _send_line() was a silent no-op when the serial
# handle was None, and the ESP's ack/error replies were only logged, never
# correlated with the request. So a closed link or an ESP range error still
# looked like success to the CLI / brain.
#
# The fix: _send_line() reports whether the bytes were written, the reader
# thread publishes each ESP ack/error (_on_ack / _on_error), and _dispatch()
# waits (bounded, ack_timeout_ms) for one of them before replying — so
# "ok" means the ESP executed the command.
#
# Scenarios covered (serial + yaml stubbed, real bridge.py loaded):
#   1. _send_line with serial handle None  -> False (drop reported)
#   2. _send_line with a live handle       -> True, line written + flushed
#   3. DEFAULTS / config: ack_timeout_ms present (500)
#   4. _on_ack publishes the ack + state (last_ack_ms / last_seq)
#   5. _on_error publishes the error (code / field / seq)
#   6. ack supersedes a stale pending error
#   7. drive, serial closed                -> ok:false "serial link down"
#   8. drive, ESP acks                     -> ok:true (+seq)
#   9. drive, ESP range error              -> ok:false code=range field=speed
#  10. drive, no ack (ESP silent)          -> ok:false timeout (bounded wait)
#  11. drive clamped + acked               -> ok:true AND clamped reported
#  12. pan / tilt / pan-rel / tilt-rel / center / sweep / stop with ack
#      -> ok:true each (the full acked command set)
#  13. pan out-of-range (ESP error)        -> ok:false (surfaced)
#  14. get_wifi / set_wifi / reboot        -> get_wifi waits for its wifi line; set_wifi acked; reboot ok:true
#  15. timeout is bounded (ack_timeout_ms honoured, ~10x faster to fail)
#  16. (issue #137) a stale keep-alive ack (no id) cannot confirm a later
#      out-of-range pan: the ESP error for that command is reported
#  17. (issue #137) a keep-alive ack arriving while a command waits does not
#      confirm it -> bounded timeout, ok:false
#  18. (issue #137) a late reply to a timed-out command does not confirm the
#      next command
#  19. (issue #137) two concurrent clients each get the reply to their own id,
#      even when the ESP answers in reverse order
#  20. (issue #137) each command line handed to the serial port carries a
#      distinct integer request id
#
# Usage: python3 tests/bridge_ack_verification_harness.py
import importlib.util
import io
import json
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

sandbox = tempfile.mkdtemp(prefix="tankie_bridge_ack_harness_")
sent = []


_bridge_no = 0


def make_bridge(**overrides):
    global _bridge_no
    _bridge_no += 1
    cfg = dict(mod.DEFAULTS)
    # One state file per bridge: delayed replies from an earlier bridge's
    # thread must not race this one on a shared state.json.tmp.
    cfg["state_file"] = os.path.join(sandbox, "state-%d.json" % _bridge_no)
    cfg["socket_path"] = os.path.join(sandbox, "bridge.sock")
    # Issue #193: src-less commands count as cli. Maintenance mode is on so
    # they pass the gate; AI-source tests switch the modes explicitly.
    cfg["maintenance_start"] = True
    cfg.update(overrides)
    b = mod.Bridge(cfg)
    b._serial = None  # start "closed" unless a test installs a FakeSerial
    return b


class FakeSerial:
    """In-memory stand-in for pyserial: records written bytes."""

    def __init__(self):
        self.buf = io.BytesIO()
        self.flushed = 0

    def write(self, data):
        self.buf.write(data)

    def flush(self):
        self.flushed += 1

    def lines(self):
        return [ln for ln in self.buf.getvalue().decode().splitlines() if ln]


class FakeESP(FakeSerial):
    """Serial stand-in that answers each command line like the firmware (#137).

    Every written line that carries an "id" gets an ack (or an error when its
    command is in `reject`) echoing that id. Lines without an id get an
    id-less ack, like a keep-alive drive. `silent` suppresses all replies.
    `hold` collects requests instead of answering, so a test can answer them
    later, in any order, via `answer_held()`.
    """

    def __init__(self, bridge, reject=None, silent=False, hold=False, seq_base=0,
                 delay=0.0):
        super().__init__()
        self.bridge = bridge
        self.reject = reject or {}
        self.silent = silent
        self.hold = hold
        self.delay = delay      # seconds before each reply (a real UART is async)
        self.held = []
        self.seq = seq_base
        self.seq_by_id = {}

    def write(self, data):
        super().write(data)
        for ln in data.decode().splitlines():
            obj = json.loads(ln)
            if self.silent:
                continue
            if self.hold:
                self.held.append(obj)
                continue
            if self.delay:
                threading.Timer(self.delay, self.reply, [obj]).start()
                continue
            self.reply(obj)

    def reply(self, obj):
        self.seq += 1
        msg = {"seq": self.seq}
        if "id" in obj:
            msg["id"] = obj["id"]
            self.seq_by_id[obj["id"]] = self.seq
        if obj["cmd"] in self.reject:
            code, field = self.reject[obj["cmd"]]
            self.bridge._on_error(dict(msg, type="error", code=code, field=field))
        else:
            self.bridge._on_ack(dict(msg, type="ack"))

    def answer_held(self, order=None):
        held = self.held if order is None else [self.held[i] for i in order]
        self.held = []
        for obj in held:
            self.reply(obj)


# --- T1: _send_line reports a dropped line ----------------------------------
print("T1: _send_line with serial handle None -> False (drop reported)")
b = make_bridge()
check(b._send_line({"cmd": "drive", "speed": 10}) is False,
      "closed handle -> False")

# --- T2: _send_line writes + flushes when live -------------------------------
print("T2: _send_line with a live handle -> True, line written + flushed")
b = make_bridge()
fs = FakeSerial()
with b._serial_lock:
    b._serial = fs
check(b._send_line({"cmd": "drive", "speed": 10, "steer": 0}) is True,
      "live handle -> True")
check(fs.lines() == ['{"cmd":"drive","speed":10,"steer":0}'],
      "exact NDJSON line written: %r" % fs.lines())
check(fs.flushed >= 1, "flushed")

# --- T3: ack_timeout_ms present in DEFAULTS ----------------------------------
print("T3: DEFAULTS include ack_timeout_ms (500)")
check(mod.DEFAULTS.get("ack_timeout_ms") == 500,
      "DEFAULTS.ack_timeout_ms == 500: %r" % mod.DEFAULTS.get("ack_timeout_ms"))

# --- T4: _on_ack publishes the ack + state -----------------------------------
print("T4: _on_ack publishes the ack and updates state")
b = make_bridge()
b._on_ack({"seq": 7})
st = b.state.read()
check(st.get("last_seq") == 7, "state.last_seq == 7: %r" % st.get("last_seq"))
check(int(st.get("last_ack_ms", 0)) > 0, "state.last_ack_ms set")

# --- T5: _on_error publishes the error ---------------------------------------
print("T5: _on_error publishes code/field/seq")
b = make_bridge()
b._on_error({"seq": 8, "code": "range", "field": "speed"})
st = b.state.read()
check(st.get("last_seq") == 8, "state.last_seq == 8: %r" % st.get("last_seq"))

# --- T6: id-less ack / error completes nothing (issue #137) ------------------
print("T6: leftover id-less ack / error do not satisfy a later command")
b = make_bridge(ack_timeout_ms=100)
b._on_error({"seq": 1, "code": "range", "field": "speed"})
b._on_ack({"seq": 2})
with b._serial_lock:
    b._serial = FakeSerial()  # the ESP stays silent for the next command
res = b._dispatch({"cmd": "pan", "angle": 90})
check(res.get("ok") is False and "no ack" in res.get("error", ""),
      "later command times out, not confirmed by leftovers: %r" % res)

# --- T7: drive while serial closed -> ok:false (acceptance #1) ---------------
print("T7: drive with serial closed -> ok:false (not ok:true)")
b = make_bridge()
res = b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})
check(res.get("ok") is False, "ok is False: %r" % res)
check("serial link down" in res.get("error", ""), "error names the drop: %r" % res)

# --- T8: drive acked by the ESP -> ok:true -----------------------------------
print("T8: drive acked by the ESP -> ok:true (+seq)")
b = make_bridge()
with b._serial_lock:
    b._serial = FakeSerial()
b._serial = FakeESP(b)  # the ESP (reader thread) confirms with the id
res = b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})
check(res.get("ok") is True, "ok is True: %r" % res)
check(res.get("seq") == 1, "seq reported: %r" % res)

# --- T9: drive rejected by the ESP -> ok:false (acceptance #2) ---------------
print("T9: drive with an ESP range error -> ok:false (error surfaced)")
b = make_bridge()
b._serial = FakeESP(b, reject={"drive": ("range", "speed")})
res = b._dispatch({"cmd": "drive", "speed": 999, "steer": 0})
check(res.get("ok") is False, "ok is False: %r" % res)
check("range" in res.get("error", "") and "speed" in res.get("error", ""),
      "code+field surfaced: %r" % res)

# --- T10: ESP silent -> bounded timeout -> ok:false --------------------------
print("T10: drive with no ack (ESP silent) -> ok:false timeout, bounded wait")
b = make_bridge()
with b._serial_lock:
    b._serial = FakeSerial()
t0 = time.monotonic()
res = b._dispatch({"cmd": "drive", "speed": 10, "steer": 0})
elapsed = time.monotonic() - t0
check(res.get("ok") is False, "ok is False: %r" % res)
check("ack" in res.get("error", ""), "timeout error named: %r" % res)
check(0.4 <= elapsed <= 1.0, "waited ~ack_timeout_ms (0.5s): %.3fs" % elapsed)

# --- T11: clamped drive still reports ok + clamped ---------------------------
print("T11: clamped drive, acked -> ok:true AND clamped reported")
b = make_bridge(auto_profile={"enabled": True, "max_speed": 40, "max_steer": 255},
                 control_start={"drive": "ai"})  # issue #193: src ai needs ai drive mode
with b._serial_lock:
    b._serial = FakeESP(b)
res = b._dispatch({"cmd": "drive", "speed": 100, "steer": 0, "src": "ai"})  # issue #192: auto_profile is for AI sources
check(res.get("ok") is True, "ok is True: %r" % res)
check(res.get("clamped") == {"speed": 40, "steer": 0}, "clamped kept: %r" % res)
check(b.state.read().get("last_command") ==
      {"cmd": "drive", "speed": 40, "steer": 0}, "clamped value stored")

# --- T12: the full acked command set -----------------------------------------
print("T12: pan / tilt / pan-rel / tilt-rel / center / sweep / stop -> ok:true")
cmds = [
    {"cmd": "pan", "angle": 90},
    {"cmd": "tilt", "angle": 30},
    {"cmd": "pan-rel", "delta": 20},
    {"cmd": "tilt-rel", "delta": -10},
    {"cmd": "center"},
    {"cmd": "sweep", "axis": "pan", "from": 0, "to": 180, "steps": 20},
    {"cmd": "stop"},
]
for c in cmds:
    b = make_bridge()
    with b._serial_lock:
        b._serial = FakeESP(b)
    res = b._dispatch(c)
    check(res.get("ok") is True, "%s -> ok: %r" % (c["cmd"], res))

# --- T13: pan out-of-range (ESP error) -> ok:false ----------------------------
print("T13: pan out-of-range (ESP error) -> ok:false")
b = make_bridge()
with b._serial_lock:
    b._serial = FakeESP(b, reject={"pan": ("range", "pan")})
res = b._dispatch({"cmd": "pan", "angle": 199})
check(res.get("ok") is False, "ok is False: %r" % res)
check("pan" in res.get("error", ""), "field surfaced: %r" % res)

# --- T14: get_wifi needs a wifi reply; reboot is fire-and-forget; set_wifi is acked --
print("T14: get_wifi waits for its wifi reply (silent ESP -> ok:false); reboot -> ok:true; set_wifi -> acked (issue #178, #199)")
b = make_bridge()
with b._serial_lock:
    b._serial = FakeSerial()
res = b._dispatch({"cmd": "get_wifi"})
check(res.get("ok") is False and "no wifi reply" in res.get("error", ""),
      "get_wifi with no wifi line -> ok:false: %r" % res)
with b._serial_lock:
    b._serial = FakeESP(b)
res = b._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": "hunter2"})
check(res.get("ok") is True, "set_wifi ok (the ESP acks it): %r" % res)
with b._serial_lock:
    b._serial = FakeSerial()
res = b._dispatch({"cmd": "reboot"})
check(res.get("ok") is True, "reboot ok: %r" % res)

# --- T15: timeout is configurable (bounded) ----------------------------------
print("T15: ack_timeout_ms honoured (small window fails fast)")
b = make_bridge(ack_timeout_ms=100)
with b._serial_lock:
    b._serial = FakeSerial()
t0 = time.monotonic()
res = b._dispatch({"cmd": "drive", "speed": 10, "steer": 0})
elapsed = time.monotonic() - t0
check(res.get("ok") is False, "ok is False: %r" % res)
check(elapsed < 0.5, "failed fast (~100ms): %.3fs" % elapsed)

# --- T16: stale keep-alive ack must not confirm a later command (#137) -----
print("T16: stale keep-alive ack does not confirm a later out-of-range pan")
b = make_bridge(ack_timeout_ms=300)
with b._serial_lock:
    # The ESP's error for the pan arrives ~50 ms after the write, as on a UART.
    b._serial = FakeESP(b, reject={"pan": ("range", "pan")}, delay=0.05)
b._on_ack({"type": "ack", "seq": 41})  # keep-alive ack nobody consumed
res = b._dispatch({"cmd": "pan", "angle": 999})
check(res.get("ok") is False, "ok is False (not seq 41): %r" % res)
check("rejected pan" in res.get("error", ""), "ESP error reported: %r" % res)
check("seq" not in res, "no seq leaked from the stale ack: %r" % res)

# --- T17: keep-alive ack during the wait does not confirm (#137) -----------
print("T17: keep-alive acks (no id) while waiting -> bounded timeout, ok:false")
b = make_bridge(ack_timeout_ms=300)
class KeepAliveOnlyESP(FakeSerial):
    def write(self, data):
        super().write(data)
        # The ESP chatters keep-alive acks (no id) on every write, never the
        # command's own reply.
        b._on_ack({"seq": 9})
        b._on_ack({"seq": 10})
with b._serial_lock:
    b._serial = KeepAliveOnlyESP()
t0 = time.monotonic()
res = b._dispatch({"cmd": "pan", "angle": 90})
elapsed = time.monotonic() - t0
check(res.get("ok") is False, "ok is False: %r" % res)
check("no ack" in res.get("error", ""), "timeout named: %r" % res)
check(0.2 <= elapsed <= 1.0, "bounded wait (~300ms): %.3fs" % elapsed)

# --- T18: late reply to a timed-out command is ignored (#137) ---------------
print("T18: late reply to a timed-out command does not confirm the next one")
b = make_bridge(ack_timeout_ms=100)
esp = FakeESP(b, silent=True)
with b._serial_lock:
    b._serial = esp
res1 = b._dispatch({"cmd": "pan", "angle": 10})
check(res1.get("ok") is False, "first command timed out: %r" % res1)
late_id = json.loads(esp.lines()[0]).get("id")
b._on_ack({"seq": 50, "id": late_id})  # the late reply arrives now
res2 = b._dispatch({"cmd": "pan", "angle": 20})  # silent ESP again
check(res2.get("ok") is False, "second command not confirmed by late reply: %r" % res2)

# --- T19: concurrent clients each get their own reply (#137) ----------------
print("T19: two concurrent clients each get their own ESP reply")
b = make_bridge(ack_timeout_ms=2000)
esp = FakeESP(b, hold=True, seq_base=100)
with b._serial_lock:
    b._serial = esp
results = {}

def client(name, cmd):
    results[name] = b._dispatch(cmd)

ta = threading.Thread(target=client, args=("pan", {"cmd": "pan", "angle": 30}))
tb = threading.Thread(target=client, args=("tilt", {"cmd": "tilt", "angle": 40}))
ta.start()
time.sleep(0.05)
tb.start()
deadline = time.monotonic() + 2.0
while len(esp.held) < 2 and time.monotonic() < deadline:
    time.sleep(0.01)
check(len(esp.held) == 2, "both requests reached the ESP: %d" % len(esp.held))
pan_id = next(o.get("id") for o in esp.held if o["cmd"] == "pan")
tilt_id = next(o.get("id") for o in esp.held if o["cmd"] == "tilt")
esp.answer_held(order=[1, 0])  # the ESP answers the second request first
ta.join(3)
tb.join(3)
check(results.get("pan", {}).get("ok") is True, "pan client ok: %r" % results.get("pan"))
check(results.get("tilt", {}).get("ok") is True, "tilt client ok: %r" % results.get("tilt"))
check(results.get("pan", {}).get("seq") == esp.seq_by_id.get(pan_id),
      "pan client got the reply for its own id: %r" % results.get("pan"))
check(results.get("tilt", {}).get("seq") == esp.seq_by_id.get(tilt_id),
      "tilt client got the reply for its own id: %r" % results.get("tilt"))

# --- T20: request id is on the wire (#137) -----------------------------------
print("T20: each command line carries an integer id that differs per command")
b = make_bridge()
esp = FakeESP(b)
with b._serial_lock:
    b._serial = esp
b._dispatch({"cmd": "pan", "angle": 90})
b._dispatch({"cmd": "center"})
ids = [json.loads(ln).get("id") for ln in esp.lines()]
check(len(ids) == 2 and all(isinstance(i, int) for i in ids), "int ids on the wire: %r" % ids)
check(len(set(ids)) == 2, "ids differ per command: %r" % ids)

print()
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge ack-verification (issue #106) checks passed")
