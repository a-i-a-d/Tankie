#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py — issue #31.
#
# Stubs the third-party deps (serial, yaml), then loads the REAL bridge.py
# and exercises:
#   1. _clamp_drive against the auto_profile (enabled/disabled, speed/steer)
#   2. _dispatch for the new pan-rel / tilt-rel / center / sweep commands
#      (issue #106: each is acked by the simulated ESP -> ok:true)
#      (asserts the exact NDJSON line handed to the serial port)
#   3. the `clamped` reply shape on drive
#
# Usage: python3 tests/bridge_auto_profile_harness.py
import importlib.util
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

# --- build a Bridge with a temp state store + a capture on _send_line -------
sandbox = tempfile.mkdtemp(prefix="tankie_bridge_harness_")
sent = []


def wire(obj):
    """The command as the ESP sees it, without the request id (issue #137)."""
    return {k: v for k, v in obj.items() if k != "id"}


def make_bridge(auto_profile):
    cfg = dict(mod.DEFAULTS)
    cfg["state_file"] = os.path.join(sandbox, "state.json")
    cfg["socket_path"] = os.path.join(sandbox, "bridge.sock")
    cfg["auto_profile"] = auto_profile
    # Issue #193: src-less commands count as cli, which needs maintenance mode.
    # The start mode is human; AI blocks switch with set_modes().
    cfg["maintenance_start"] = True
    b = mod.Bridge(cfg)
    def _capture(obj):
        sent.append(obj)
        # Simulate the ESP: every command it accepts is acked, echoing the
        # request id (issue #106, #137).
        b._on_ack({"seq": 1, "id": obj.get("id")})
        return True
    b._send_line = _capture
    return b


def set_modes(b, cls):
    """Switch drive and camera to the mode of a source class (issue #193).

    Sent as src=ui, the only source allowed to switch. Callers clear `sent`
    after this, so the stop line a drive-mode change writes is not counted.
    """
    mode = "ai" if cls == "ai" else "human"
    res = b._dispatch({"cmd": "control", "drive": mode, "camera": mode, "src": "ui"})
    check(res.get("ok") is True, "control -> %s mode: %r" % (mode, res))


# --- T1: _clamp_drive clamps speed + steer ----------------------------------
print("T1: _clamp_drive clamps to the auto profile")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
check(b._clamp_drive(40, 0) == (40, 0, None), "at-limit speed not clamped")
check(b._clamp_drive(50, 0) == (40, 0, {"speed": 40, "steer": 0}),
      "over-limit speed clamped to 40")
check(b._clamp_drive(-50, 0) == (-40, 0, {"speed": -40, "steer": 0}),
      "negative over-limit clamped to -40")
check(b._clamp_drive(0, 100) == (0, 100, None), "at-limit steer not clamped")
check(b._clamp_drive(0, 200) == (0, 100, {"speed": 0, "steer": 100}),
      "over-limit steer clamped to 100")
check(b._clamp_drive(0, -200) == (0, -100, {"speed": 0, "steer": -100}),
      "negative over-limit steer clamped to -100")
check(b._clamp_drive(255, 255) == (40, 100, {"speed": 40, "steer": 100}),
      "full-range clamped to profile")

# --- T2: _clamp_drive disabled passes through --------------------------------
print("T2: _clamp_drive disabled -> no clamp")
b = make_bridge({"enabled": False, "max_speed": 40, "max_steer": 100})
check(b._clamp_drive(255, 255) == (255, 255, None), "disabled: full range passes")
b = make_bridge({})  # no enabled key
check(b._clamp_drive(255, 255) == (255, 255, None), "missing enabled: passes")

# --- T3: _dispatch drive returns clamped reply -------------------------------
print("T3: _dispatch drive clamps + reports clamped in reply")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
set_modes(b, "ai")
sent.clear()
res = b._dispatch({"cmd": "drive", "speed": 100, "steer": 200, "src": "ai"})
check(res.get("ok") is True, "drive ok: " + repr(res))
check(res.get("clamped") == {"speed": 40, "steer": 100},
      "clamped reported: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "drive", "speed": 40, "steer": 100},
      "clamped line sent: " + repr(sent))
# within-limit -> no clamped key
sent.clear()
res = b._dispatch({"cmd": "drive", "speed": 10, "steer": 0, "src": "ai"})
check(res.get("ok") is True and "clamped" not in res,
      "within-limit no clamped key: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "drive", "speed": 10, "steer": 0},
      "within-limit line sent: " + repr(sent))

# --- T4: new pan/tilt command dispatches -------------------------------------
print("T4: pan-rel / tilt-rel / center / sweep dispatch")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})

sent.clear()
res = b._dispatch({"cmd": "pan-rel", "delta": 20})
check(res.get("ok") is True, "pan-rel ok: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "pan-rel", "delta": 20},
      "pan-rel line: " + repr(sent))

sent.clear()
res = b._dispatch({"cmd": "tilt-rel", "delta": -10})
check(res.get("ok") is True, "tilt-rel ok: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "tilt-rel", "delta": -10},
      "tilt-rel line: " + repr(sent))

sent.clear()
res = b._dispatch({"cmd": "center"})
check(res.get("ok") is True, "center ok: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "center"}, "center line: " + repr(sent))

sent.clear()
res = b._dispatch({"cmd": "sweep", "axis": "pan", "from": 0, "to": 180, "steps": 20})
check(res.get("ok") is True, "sweep ok: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "sweep", "axis": "pan", "from": 0,
                            "to": 180, "steps": 20},
      "sweep line: " + repr(sent))

# --- T5: sweep validation -----------------------------------------------------
print("T5: sweep validation rejects bad params")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
res = b._dispatch({"cmd": "sweep", "axis": "yaw", "from": 0, "to": 180, "steps": 5})
check("error" in res, "bad axis rejected: " + repr(res))
res = b._dispatch({"cmd": "sweep", "axis": "pan", "from": 0, "to": 181, "steps": 5})
check("error" in res, "to>180 rejected: " + repr(res))
res = b._dispatch({"cmd": "sweep", "axis": "pan", "from": 0, "to": 180, "steps": 0})
check("error" in res, "steps=0 rejected: " + repr(res))
res = b._dispatch({"cmd": "sweep", "axis": "pan", "from": 0, "to": 180, "steps": 51})
check("error" in res, "steps=51 rejected: " + repr(res))
res = b._dispatch({"cmd": "sweep", "axis": "pan", "to": 180, "steps": 5})
check("error" in res, "missing from rejected: " + repr(res))

# --- T6: src -> source class (issue #192) ------------------------------------
# getattr keeps the script running (as FAILs) on a bridge.py without command_src.
print("T6: command_src maps src to a source class")
csrc = getattr(mod, "command_src", lambda c: None)
check(csrc({"cmd": "drive"}) == ("cli", "human"), "missing src -> cli/human")
check(csrc({"src": "brain"}) == ("brain", "ai"), "brain -> ai")
check(csrc({"src": "ai"}) == ("ai", "ai"), "ai -> ai")
check(csrc({"src": "ui"}) == ("ui", "human"), "ui -> human")
check(csrc({"src": "cli"}) == ("cli", "human"), "cli -> human")
check(csrc({"src": "bogus"}) == ("cli", "human"), "unknown src -> cli/human")
check(csrc({"src": 5}) == ("cli", "human"), "int src -> cli/human")
check(csrc({"src": ["ai"]}) == ("cli", "human"), "list src -> cli/human")
check(csrc({"src": None}) == ("cli", "human"), "null src -> cli/human")

# --- T7: auto_profile clamps AI sources only ---------------------------------
print("T7: auto_profile clamps AI sources (brain, ai) only")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
for src in ("brain", "ai"):
    set_modes(b, "ai")
    sent.clear()
    res = b._dispatch({"cmd": "drive", "speed": 100, "steer": 200, "src": src})
    check(res.get("clamped") == {"speed": 40, "steer": 100},
          "src=%s clamped by auto_profile: %r" % (src, res))
    check(sent and wire(sent[-1]) == {"cmd": "drive", "speed": 40, "steer": 100},
          "src=%s clamped line on the wire: %r" % (src, sent))

# --- T8: auto_profile does NOT clamp human sources ---------------------------
print("T8: auto_profile does not clamp ui / cli / missing / unknown src")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
for extra in ({"src": "ui"}, {"src": "cli"}, {}, {"src": "bogus"}, {"src": 7}):
    sent.clear()
    res = b._dispatch(dict({"cmd": "drive", "speed": 100, "steer": 200}, **extra))
    check("clamped" not in res and res.get("ok") is True,
          "%r not clamped: %r" % (extra, res))
    check(sent and wire(sent[-1]) == {"cmd": "drive", "speed": 100, "steer": 200},
          "%r full-range line on the wire: %r" % (extra, sent))

# --- T9: human_profile clamps human sources when enabled ---------------------
print("T9: human_profile clamps ui / cli / missing src when enabled")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
b.cfg["human_profile"] = {"enabled": True, "max_speed": 20, "max_steer": 30}
for extra in ({"src": "ui"}, {"src": "cli"}, {}):
    sent.clear()
    res = b._dispatch(dict({"cmd": "drive", "speed": 100, "steer": -200}, **extra))
    check(res.get("clamped") == {"speed": 20, "steer": -30},
          "%r clamped by human_profile: %r" % (extra, res))
    check(sent and wire(sent[-1]) == {"cmd": "drive", "speed": 20, "steer": -30},
          "%r clamped line on the wire: %r" % (extra, sent))
# AI sources keep their own profile (auto_profile 40/100), not human_profile.
set_modes(b, "ai")
sent.clear()
res = b._dispatch({"cmd": "drive", "speed": 100, "steer": 200, "src": "ai"})
check(res.get("clamped") == {"speed": 40, "steer": 100},
      "ai still uses auto_profile with human_profile on: %r" % res)

# human_profile disabled (the default): human drive passes at full range.
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
b.cfg["human_profile"] = {"enabled": False, "max_speed": 20, "max_steer": 30}
res = b._dispatch({"cmd": "drive", "speed": 100, "steer": 200, "src": "ui"})
check("clamped" not in res, "human_profile disabled: no clamp: " + repr(res))
check(mod.DEFAULTS.get("human_profile") ==
      {"enabled": False, "max_speed": 255, "max_steer": 255},
      "DEFAULTS human_profile is off at full range")

# --- T10: keep-alive re-sends the source-specific clamped values -------------
print("T10: keep-alive re-sends the clamped values of the sending source")


def keepalive_drives(bridge, n):
    """Run the real writer loop until it has sent n keep-alive drive lines."""
    bridge.cfg["keepalive_ms"] = 5
    sent.clear()
    t = threading.Thread(target=bridge._writer_loop, daemon=True)
    t.start()
    deadline = time.time() + 5.0
    while len(sent) < n and time.time() < deadline:
        time.sleep(0.005)
    bridge._stop.set()
    t.join(2.0)
    return [wire(m) for m in sent if m.get("cmd") == "drive"]


b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
b.cfg["human_profile"] = {"enabled": True, "max_speed": 20, "max_steer": 30}
set_modes(b, "ai")
b._dispatch({"cmd": "drive", "speed": 100, "steer": 200, "src": "brain"})
drives = keepalive_drives(b, 3)
check(len(drives) >= 3 and all(d == {"cmd": "drive", "speed": 40, "steer": 100}
                               for d in drives),
      "AI keep-alive re-sends 40/100: " + repr(drives[:3]))

b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
b.cfg["human_profile"] = {"enabled": True, "max_speed": 20, "max_steer": 30}
b._dispatch({"cmd": "drive", "speed": 100, "steer": 200, "src": "ui"})
drives = keepalive_drives(b, 3)
check(len(drives) >= 3 and all(d == {"cmd": "drive", "speed": 20, "steer": 30}
                               for d in drives),
      "human keep-alive re-sends 20/30: " + repr(drives[:3]))

b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
b._dispatch({"cmd": "drive", "speed": 100, "steer": 200, "src": "cli"})
drives = keepalive_drives(b, 3)
check(len(drives) >= 3 and all(d == {"cmd": "drive", "speed": 100, "steer": 200}
                               for d in drives),
      "unprofiled cli keep-alive re-sends the full-range values: " + repr(drives[:3]))

# --- T11: src never reaches the serial wire ----------------------------------
print("T11: src is never forwarded to the ESP")
b = make_bridge({"enabled": True, "max_speed": 40, "max_steer": 100})
for cmd in ({"cmd": "drive", "speed": 10, "steer": 0},
            {"cmd": "pan", "angle": 45},
            {"cmd": "tilt", "angle": 45},
            {"cmd": "pan-rel", "delta": 5},
            {"cmd": "tilt-rel", "delta": -5},
            {"cmd": "center"},
            {"cmd": "sweep", "axis": "pan", "from": 0, "to": 90, "steps": 3},
            {"cmd": "stop"}):
    for src in ("brain", "ai", "ui", "cli"):
        set_modes(b, "ai" if src in ("brain", "ai") else "human")
        sent.clear()
        b._dispatch(dict(cmd, src=src))
        check(sent and all("src" not in m for m in sent),
              "%s src=%s: no src on the wire: %r" % (cmd["cmd"], src, sent))

print()
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge auto-profile + new-command + src checks passed")
