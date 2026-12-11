#!/usr/bin/env python3
"""Issue #144: link liveness -- link_up must reflect whether the ESP is talking.

Before this fix the bridge reported link_up=True as soon as the serial port
opened (start()) and only cleared it on a read/write error, a stop() or a
hello mismatch. An ESP that kept the port open but went quiet (crashed,
froze, half-alive USB serial adapter) therefore reported "up" forever while
the tank never moved.

The fix (bridge.py):
  * the reader stamps _last_rx_at (monotonic) and _last_rx_wall (ISO) with
    every received line -- any non-empty line counts, JSON or not;
  * _check_link_silence (writer loop, link_silence_ms window, default 3000)
    fails the link closed once -- active drive cleared, drive mode -> human,
    one best-effort stop, control published -- and fails it open again when a
    line arrives within the window;
  * start() seeds the window, so a port that opens but stays silent goes down
    after the grace period; the serial-reopen path keeps the stale stamp, so
    a dropped-then-dead link stays down (issue #161 review).

Scenarios L1-L15 below; all deterministic (injected now=) except L10-L12,
which run the real reader/writer loops with short windows, and L14, which
runs a real start()/stop() cycle. Stubs: serial and
yaml, as in bridge_proto_harness.py. Run: python3 tests/bridge_link_liveness_harness.py
"""
import importlib.util
import logging
import os
import sys
import tempfile
import threading
import time
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_PY = os.path.join(REPO, "raspberry_pi", "serial_bridge", "bridge.py")
CONF_YAML = os.path.join(REPO, "raspberry_pi", "conf", "serial_bridge.yaml")

failures = []


def check(cond, label):
    print(("ok   " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


# --- stubs (bridge.py imports serial and yaml at module load) ---------------
serial_stub = types.ModuleType("serial")


class _Serial:
    def __init__(self, *a, **k):
        pass

    # L14 runs a real start()/stop(): an idle port (no data, no error) keeps
    # the reader loop out of the reopen-backoff path.
    @property
    def in_waiting(self):
        return 0

    def read(self, n=1):
        return b""

    def write(self, data):
        return len(data)

    def reset_input_buffer(self):
        pass

    def close(self):
        pass


serial_stub.Serial = _Serial
serial_stub.SerialException = OSError
sys.modules.setdefault("serial", serial_stub)

yaml_stub = types.ModuleType("yaml")
yaml_stub.safe_load = lambda *a, **k: {}
sys.modules.setdefault("yaml", yaml_stub)

spec = importlib.util.spec_from_file_location("tankie_bridge_144", BRIDGE_PY)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.log.setLevel(logging.CRITICAL)  # keep the harness output readable

sandbox = tempfile.mkdtemp(prefix="tankie144-")
_n = {"bridge": 0}


def make_bridge(**overrides):
    """A bridge whose serial writes are captured in b.sent (proto-harness idiom)."""
    _n["bridge"] += 1
    cfg = dict(mod.DEFAULTS)
    cfg["state_file"] = os.path.join(sandbox, "state-%d.json" % _n["bridge"])
    cfg["state_post_mortem_path"] = os.path.join(sandbox, "pm-%d.json" % _n["bridge"])
    cfg["socket_path"] = os.path.join(sandbox, "bridge.sock")
    # _connect_serial() checks os.path.exists(port) before opening; /dev/null
    # always exists, and the stub Serial ignores the port anyway (L14).
    cfg["serial_port"] = "/dev/null"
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
    """Serves the given bytes, then waits for the bridge to stop (proto harness)."""

    def __init__(self, data, stop_event):
        self.buf = bytearray(data)
        self.stop_event = stop_event

    @property
    def in_waiting(self):
        return len(self.buf)

    def read(self, n=1):
        if self.buf:
            out = bytes(self.buf[:n])
            self.buf = self.buf[n:]
            return out
        self.stop_event.wait()
        return b"\n"

    def write(self, data):
        return len(data)

    def close(self):
        pass


# --- L1: the config key exists and the template matches DEFAULTS --------------
check(mod.DEFAULTS.get("link_silence_ms") == 3000,
      "L1: DEFAULTS link_silence_ms == 3000")
with open(CONF_YAML, encoding="utf-8") as fh:
    yaml_text = fh.read()
check("link_silence_ms: 3000" in yaml_text,
      "L1: the shipped yaml sets link_silence_ms: 3000 (drift test: values match)")

# --- L2: port never opened -> no verdict ---------------------------------------
b = make_bridge()
b._check_link_silence(time.monotonic())
check(b._last_rx_at is None and not b.sent
      and b.state.read().get("link_up") is False,
      "L2: no stamp (port never opened) -> no verdict, nothing sent")

# --- L3: window 0 disables the check -------------------------------------------
b = make_bridge(link_silence_ms=0)
check(b._link_silence_s == 0, "L3: link_silence_ms 0 -> _link_silence_s == 0")
b.state.update(link_up=True)
b._last_rx_at = time.monotonic() - 99
b._check_link_silence(time.monotonic())
check(b.state.read().get("link_up") is True and not b.sent,
      "L3: disabled check never fires, even with a stale stamp")

# --- L4: fresh lines change nothing --------------------------------------------
b = make_bridge()
b.state.update(link_up=True)
b._control["drive"] = "ai"
b._active_drive = {"speed": 5, "steer": 0, "source": "ai"}
b._last_rx_at = time.monotonic()
b._check_link_silence(time.monotonic())
check(b.state.read().get("link_up") is True and not b.sent
      and b._active_drive == {"speed": 5, "steer": 0, "source": "ai"}
      and b._control["drive"] == "ai",
      "L4: a line within the window -> no transition, drive untouched")

# --- L5: silence fails closed ----------------------------------------------------
b = make_bridge()
b.state.update(link_up=True)
b._control["drive"] = "ai"
b._active_drive = {"speed": 50, "steer": 10, "source": "ai"}
b._last_rx_at = time.monotonic() - 10
now = time.monotonic()
b._check_link_silence(now)
st = b.state.read()
check(st.get("link_up") is False, "L5: silent link goes down")
check(b._active_drive is None, "L5: active drive cleared")
check(b._control["drive"] == "human", "L5: drive mode switched to human")
check([o for o in b.sent if o.get("cmd") == "stop"] == [{"cmd": "stop"}],
      "L5: exactly one bare stop on the wire")
check((st.get("control") or {}).get("drive") == "human",
      "L5: the new control state is published")

# --- L6: the transition fires once, not every tick -------------------------------
b = make_bridge()
b.state.update(link_up=True)
b._active_drive = {"speed": 5, "steer": 0}
b._last_rx_at = time.monotonic() - 10
now = time.monotonic()
b._check_link_silence(now)
b._check_link_silence(now + 1)
b._check_link_silence(now + 2)
check(len(b.sent) == 1 and b.state.read().get("link_up") is False,
      "L6: still silent -> one stop total, link stays down")

# --- L7: a line brings the link back up ------------------------------------------
b = make_bridge()
b.state.update(link_up=False)
b._control["drive"] = "human"
b._last_rx_at = time.monotonic() - 10
now = time.monotonic()
b._check_link_silence(now)
check(not b.sent, "L7: silence with an already-down link sends nothing")
b._last_rx_at = now + 0.1
b._check_link_silence(now + 0.2)
check(b.state.read().get("link_up") is True,
      "L7: a line within the window -> link up again")
check(not b.sent and b._control["drive"] == "human",
      "L7: recovery sends nothing and does not restore the drive mode")

# --- L8: last_rx_at publication ----------------------------------------------------
b = make_bridge()
b.state.update(link_up=True)
b._last_rx_at = time.monotonic()
b._last_rx_wall = "2026-12-10T00:00:00+00:00"
b._rx_wall_published = None
b._check_link_silence(time.monotonic())
check(b.state.read().get("last_rx_at") == "2026-12-10T00:00:00+00:00"
      and b._rx_wall_published == "2026-12-10T00:00:00+00:00",
      "L8: last_rx_at published to the state store, marker updated")
real_update = b.state.update
calls = {"n": 0}


def flaky_update(**kwargs):
    calls["n"] += 1
    if calls["n"] == 1:
        raise OSError("read-only state file")
    return real_update(**kwargs)


b.state.update = flaky_update
b._rx_wall_published = None
b._last_rx_wall = "2026-12-10T00:00:01+00:00"
b._check_link_silence(time.monotonic())  # must not raise
b.state.update = real_update
check(b._rx_wall_published is None,
      "L8: a failing state write does not kill the check or move the marker")

# --- L9: the stop write may fail; the fail-closed still happens --------------------
b = make_bridge()
b.state.update(link_up=True)
b._control["drive"] = "ai"
b._active_drive = {"speed": 1, "steer": 0}
b._last_rx_at = time.monotonic() - 10


def boom(obj):
    raise OSError("port gone")


b._send_line = boom
b._check_link_silence(time.monotonic())
check(b._control["drive"] == "human" and b._active_drive is None
      and b.state.read().get("link_up") is False,
      "L9: mode/drive/link fail closed even when the stop write raises")

# --- L10: the reader stamps every received line (real reader loop) ------------------
b = make_bridge()
stop_ev = threading.Event()
b._serial = FakeSerial(b'{"type": "state", "speed": 0, "steer": 0}\n', stop_ev)
rt = threading.Thread(target=b._reader_loop, daemon=True)
rt.start()
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline and b._last_rx_at is None:
    time.sleep(0.01)
stamp_mono, stamp_wall = b._last_rx_at, b._last_rx_wall
b._stop.set()  # exit the reader loop promptly (no busy-spin on FakeSerial)
stop_ev.set()
rt.join(2)
check(stamp_mono is not None and stamp_wall is not None,
      "L10: the reader stamps _last_rx_at/_last_rx_wall on a received line")

# --- L11: a non-JSON line counts too (real reader loop) ------------------------------
b = make_bridge()
stop_ev = threading.Event()
b._serial = FakeSerial(b"not json at all\n", stop_ev)
rt = threading.Thread(target=b._reader_loop, daemon=True)
rt.start()
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline and b._last_rx_at is None:
    time.sleep(0.01)
b._stop.set()  # exit the reader loop promptly (no busy-spin on FakeSerial)
stop_ev.set()
rt.join(2)
check(b._last_rx_at is not None,
      "L11: a non-JSON line stamps the liveness too (any non-empty line counts)")

# --- L12: the real writer loop fails a silent link closed -----------------------------
b = make_bridge(link_silence_ms=150, keepalive_ms=50)
b.state.update(link_up=True)
b._control["drive"] = "ai"
b._active_drive = {"speed": 50, "steer": 0, "source": "ai"}
b._last_rx_at = time.monotonic() - 1.0
b._last_rx_wall = "2026-12-10T00:00:00+00:00"
# Isolate the silence check from the command timeout (review question): a
# fresh stamp means _check_command_timeout cannot fire inside this window.
b._last_cmd_ms = int(time.time() * 1000)
wt = threading.Thread(target=b._writer_loop, daemon=True)
wt.start()
deadline = time.monotonic() + 3.0
while time.monotonic() < deadline and b.state.read().get("link_up"):
    time.sleep(0.02)
check(b.state.read().get("link_up") is False,
      "L12: the writer loop fails a silent link closed")
stops = [o for o in b.sent if o.get("cmd") == "stop"]
check(len(stops) == 1, "L12: exactly one stop (%d)" % len(stops))
check(b._active_drive is None and b._control["drive"] == "human",
      "L12: drive cleared, drive mode human")
b._last_rx_at = time.monotonic()
b._last_rx_wall = "2026-12-10T00:00:01+00:00"
deadline = time.monotonic() + 3.0
while time.monotonic() < deadline and not b.state.read().get("link_up"):
    time.sleep(0.02)
check(b.state.read().get("link_up") is True,
      "L12: the link comes back up when lines resume")
check(len([o for o in b.sent if o.get("cmd") == "stop"]) == 1,
      "L12: recovery adds no second stop")
b._stop.set()
wt.join(2)

# --- L13: the re-open path keeps the stale liveness stamp -----------------------------
b = make_bridge()
old = time.monotonic() - 30
b._last_rx_at = old
b._connect_serial = lambda: True  # the port "reconnects" on the first try
reopened = b._reopen_serial_with_backoff()
check(reopened and b._last_rx_at == old,
      "L13: the re-open path keeps the stale stamp (dropped-then-dead stays down)")

# --- L14: start() seeds the liveness window (real start/stop cycle) --------------------
b = make_bridge()
b.start()
seeded = b._last_rx_at is not None
b.stop()
check(seeded,
      "L14: start() seeds _last_rx_at, so an open-but-silent port goes down "
      "after the grace period")

# --- L15: last_rx_at is published even when the check is disabled ----------------------
b = make_bridge(link_silence_ms=0)
b.state.update(link_up=True)
b._last_rx_at = time.monotonic()
b._last_rx_wall = "2026-12-10T00:00:03+00:00"
b._check_link_silence(time.monotonic())
check(b.state.read().get("last_rx_at") == "2026-12-10T00:00:03+00:00",
      "L15: last_rx_at is published even when the silence check is disabled")

print()
if failures:
    print("FAILURES: %d" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("OK: all bridge link-liveness (issue #144) checks passed")