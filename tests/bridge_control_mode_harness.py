#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py — issue #193.
#
# Stubs the third-party deps (serial, yaml), then loads the REAL bridge.py and
# checks the control modes (drive and camera: "ai" | "human"), maintenance
# mode, the STOP kill switch, the human command timeout, and the race between
# a brain drive and a mode switch.
#
# Scenarios covered:
#   C1. start values: control_start / maintenance_start, invalid values fall
#       back to human / False with a warning; state publishes control
#   C2. drive and camera gating for every src x mode x maintenance combination
#       (rejected: ok:false, code "mode", nothing written, last_command kept)
#   C3. set_wifi / get_wifi / reboot (ui, or cli with maintenance) and
#       watchdog-test (cli with maintenance only)
#   C4. kill switch: ui stop in ai mode stops, switches drive to human and
#       clears the active drive; the next brain drive is rejected
#   C5. AI stop: accepted in ai mode (owner), rejected in human mode
#   C6. control command: ui only, validated; a drive-mode change stops and
#       clears the drive; a camera-only change writes no stop
#   C7. maintenance command: ui only; turning it off while cli drives stops
#       the tank; turning it off while ui drives does not
#   C8. human command timeout (500 ms) vs AI timeout (5000 ms); a fake clock
#       (the drive timestamp is set back) instead of sleeping
#   C9. race: a brain drive blocked mid-send (Event gate, as in keepalive K6)
#       while ui `control drive=human` runs on another thread. The switch's
#       stop is the last line on the wire and no brain drive follows it.
#   C10. the rejection log is rate limited
#
# Every wait is an Event or a bounded join; nothing sleeps for correctness.
#
# Usage: python3 tests/bridge_control_mode_harness.py
import importlib.util
import logging
import os
import sys
import tempfile
import threading
import types

failures = []


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


def wire(obj):
    """The command as the ESP sees it, without the request id (issue #137)."""
    return {k: v for k, v in obj.items() if k != "id"}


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

sandbox = tempfile.mkdtemp(prefix="tankie_bridge_control_mode_harness_")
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
    """A bridge whose serial is a list (b.sent). Every command the ESP would
    accept is acked at once, echoing its id, so accepted commands return ok."""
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


def backdate_drive(b, ms):
    """Fake clock: pretend the last drive command arrived `ms` ago."""
    with b._active_drive_lock:
        b._last_cmd_ms -= ms


def expected_allowed(mode, src, maint):
    """Drive/camera rule: ai mode -> AI sources; human mode -> ui, cli with maintenance."""
    if mode == "ai":
        return src in ("brain", "ai")
    return src == "ui" or (src == "cli" and maint)


def is_mode_reject(res):
    return res.get("ok") is False and res.get("code") == "mode"


# --- C1: start values ---------------------------------------------------------
print("C1: control_start / maintenance_start: defaults, valid values, fallback")
check(mod.DEFAULTS.get("control_start") == {"drive": "human", "camera": "human"},
      "DEFAULTS.control_start is human/human: %r" % mod.DEFAULTS.get("control_start"))
check(mod.DEFAULTS.get("maintenance_start") is False, "DEFAULTS.maintenance_start is False")
check(mod.DEFAULTS.get("command_timeout_ms_human") == 500,
      "DEFAULTS.command_timeout_ms_human == 500")

check(mod.parse_control_start(dict(mod.DEFAULTS)) == ({"drive": "human", "camera": "human"}, False),
      "defaults parse to human/human, maintenance off")
check(mod.parse_control_start({"control_start": {"drive": "ai", "camera": "human"},
                               "maintenance_start": True})
      == ({"drive": "ai", "camera": "human"}, True),
      "valid values are taken as given")
check(mod.parse_control_start({"control_start": {"drive": "ai"}})
      == ({"drive": "ai", "camera": "human"}, False),
      "a missing key takes its default (camera human)")

bad_cases = [
    ({"control_start": {"drive": "AI", "camera": "ai"}}, ({"drive": "human", "camera": "ai"}, False)),
    ({"control_start": {"drive": "robot"}}, ({"drive": "human", "camera": "human"}, False)),
    ({"control_start": {"camera": None}}, ({"drive": "human", "camera": "human"}, False)),
    ({"control_start": "ai"}, ({"drive": "human", "camera": "human"}, False)),
    ({"control_start": None}, ({"drive": "human", "camera": "human"}, False)),
    ({"maintenance_start": "yes"}, ({"drive": "human", "camera": "human"}, False)),
    ({"maintenance_start": 1}, ({"drive": "human", "camera": "human"}, False)),
    ({"maintenance_start": None}, ({"drive": "human", "camera": "human"}, False)),
]
for cfg_bad, want in bad_cases:
    logcap.records.clear()
    got = mod.parse_control_start(cfg_bad)
    warned = any(r.levelno == logging.WARNING for r in logcap.records)
    check(got == want and warned,
          "invalid %r -> %r with a warning (got %r, warned=%s)" % (cfg_bad, want, got, warned))

b = make_bridge(control_start={"drive": "ai", "camera": "human"}, maintenance_start=True)
check(b._control == {"drive": "ai", "camera": "human"} and b._maintenance is True,
      "bridge takes the configured modes: %r %r" % (b._control, b._maintenance))
b._publish_control()
st = b.state.read()
check(st.get("control") == {"drive": "ai", "camera": "human"} and st.get("maintenance") is True,
      "state publishes control + maintenance: %r %r" % (st.get("control"), st.get("maintenance")))
b = make_bridge()
b._publish_control()
st = b.state.read()
check(st.get("control") == {"drive": "human", "camera": "human"} and st.get("maintenance") is False,
      "default bridge publishes human/human, maintenance off")

# --- C2: drive and camera gating matrix ---------------------------------------
print("C2: drive and camera gating for src x mode x maintenance")
CMDS = {
    "drive": ({"cmd": "drive", "speed": 10, "steer": 0}, {"cmd": "drive", "speed": 10, "steer": 0}),
    "pan": ({"cmd": "pan", "angle": 90}, {"cmd": "pan", "angle": 90}),
    "stop": ({"cmd": "stop"}, {"cmd": "stop"}),
}
for name, (cmd, expect_wire) in CMDS.items():
    for mode in ("ai", "human"):
        for maint in (False, True):
            for src in ("brain", "ai", "ui", "cli"):
                if name == "stop" and mode == "ai" and (src == "ui" or (src == "cli" and maint)):
                    continue  # the kill switch (ui, or cli with maintenance): tested in C4
                b = make_bridge(control_start={"drive": mode, "camera": mode},
                                maintenance_start=maint)
                res = b._dispatch(dict(cmd, src=src))
                label = "%s src=%s mode=%s maint=%s" % (name, src, mode, maint)
                if name == "pan":
                    allowed = expected_allowed(b._control["camera"], src, maint)
                else:
                    allowed = expected_allowed(b._control["drive"], src, maint)
                if allowed:
                    check(res.get("ok") is True and b.sent
                          and wire(b.sent[-1]) == expect_wire and "src" not in b.sent[-1],
                          "%s: accepted, one clean line: %r %r" % (label, res, b.sent))
                else:
                    check(is_mode_reject(res) and b.sent == []
                          and b.state.read().get("last_command") is None
                          and b._active_drive is None,
                          "%s: rejected code=mode, nothing written: %r %r"
                          % (label, res, b.sent))

# A rejected message names the mode and the source (clear text).
b = make_bridge(control_start={"drive": "ai", "camera": "human"})
res = b._dispatch({"cmd": "drive", "speed": 10, "steer": 0, "src": "cli"})
check(res.get("error") == "drive is in ai mode; src=cli may not drive",
      "clear rejection text: %r" % res.get("error"))
res = b._dispatch({"cmd": "drive", "speed": 10, "steer": 0})
check(is_mode_reject(res), "src missing counts as cli (rejected in ai mode): %r" % res)

# --- C3: admin commands and watchdog-test -------------------------------------
print("C3: set_wifi / get_wifi / reboot and watchdog-test gating")
ADMIN = [{"cmd": "set_wifi", "ssid": "tankie-lan", "pass": "hunter2"},
         {"cmd": "get_wifi"}, {"cmd": "reboot"}]
for maint in (False, True):
    for src in ("brain", "ai", "ui", "cli"):
        allowed = src == "ui" or (src == "cli" and maint)
        for cmd in ADMIN:
            b = make_bridge(maintenance_start=maint)
            if cmd["cmd"] == "get_wifi":
                # get_wifi waits for the ESP's wifi line (issue #199): answer it.
                def _answer_wifi(obj, b=b):
                    b.sent.append(obj)
                    b._on_wifi({"type": "wifi", "ssid": "tankie-lan", "mode": "sta", "ip": "10.0.0.7"})
                    return True
                b._send_line = _answer_wifi
            res = b._dispatch(dict(cmd, src=src))
            label = "%s src=%s maint=%s" % (cmd["cmd"], src, maint)
            if allowed:
                check(res.get("ok") is True and b.sent and wire(b.sent[-1])["cmd"] == cmd["cmd"],
                      "%s: allowed: %r" % (label, res))
            else:
                check(is_mode_reject(res) and b.sent == [],
                      "%s: rejected, nothing written: %r" % (label, res))

for maint in (False, True):
    for src in ("brain", "ai", "ui", "cli"):
        b = make_bridge(maintenance_start=maint)
        with b._active_drive_lock:
            b._active_drive = {"speed": 30, "steer": 0, "src": "cli", "class": "human"}
        res = b._dispatch({"cmd": "watchdog-test", "src": src})
        allowed = src == "cli" and maint
        label = "watchdog-test src=%s maint=%s" % (src, maint)
        with b._active_drive_lock:
            cleared = b._active_drive is None
        if allowed:
            check(res.get("ok") is True and cleared, "%s: allowed, keep-alive dropped" % label)
        else:
            check(is_mode_reject(res) and not cleared and b.sent == [],
                  "%s: rejected, drive kept: %r" % (label, res))

# --- C4: kill switch ----------------------------------------------------------
print("C4: ui stop in ai mode is the kill switch")
b = make_bridge(control_start={"drive": "ai", "camera": "ai"}, maintenance_start=False)
res = b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
check(res.get("ok") is True, "brain drive accepted in ai mode: %r" % res)
b.sent.clear()
res = b._dispatch({"cmd": "stop", "src": "ui"})
check(res.get("ok") is True, "kill switch replies ok: %r" % res)
check(res.get("control") == {"drive": "human", "camera": "ai"},
      "reply carries control: drive human, camera unchanged: %r" % res.get("control"))
check(b.sent and wire(b.sent[-1]) == {"cmd": "stop"},
      "kill switch writes stop: %r" % b.sent)
with b._active_drive_lock:
    check(b._active_drive is None, "active drive cleared: %r" % b._active_drive)
check(b.state.read().get("control") == {"drive": "human", "camera": "ai"},
      "state publishes the new control: %r" % b.state.read().get("control"))
b.sent.clear()
res = b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
check(is_mode_reject(res) and b.sent == [],
      "next brain drive is rejected, nothing written: %r %r" % (res, b.sent))
res = b._dispatch({"cmd": "pan", "angle": 45, "src": "brain"})
check(res.get("ok") is True, "camera stays ai: brain pan still accepted: %r" % res)

# --- C4b: cli stop is the kill switch with maintenance on -------------------
print("C4b: cli stop in ai mode: kill switch with maintenance on, rejected without")
b = make_bridge(control_start={"drive": "ai", "camera": "ai"}, maintenance_start=True)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
b.sent.clear()
res = b._dispatch({"cmd": "stop", "src": "cli"})
check(res.get("ok") is True, "cli stop with maintenance (ai mode) replies ok: %r" % res)
check(res.get("control") == {"drive": "human", "camera": "ai"},
      "cli kill switch: drive human, camera unchanged: %r" % res.get("control"))
check(b.sent and wire(b.sent[-1]) == {"cmd": "stop"},
      "cli kill switch writes stop: %r" % b.sent)
with b._active_drive_lock:
    check(b._active_drive is None, "cli kill switch clears the active drive")
check(b.state.read().get("last_command") == {"cmd": "stop"},
      "accepted kill switch sets last_command")
b.sent.clear()
res = b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
check(is_mode_reject(res) and b.sent == [], "brain drive after the cli kill switch: rejected")

b = make_bridge(control_start={"drive": "ai", "camera": "ai"}, maintenance_start=False)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
b.sent.clear()
before = b.state.read().get("last_command")
res = b._dispatch({"cmd": "stop", "src": "cli"})
check(is_mode_reject(res) and b.sent == [] and b._control["drive"] == "ai",
      "cli stop without maintenance (ai mode): rejected, nothing written, mode kept: %r" % res)
check(b.state.read().get("last_command") == before,
      "rejected cli stop does not touch last_command")
with b._active_drive_lock:
    check(b._active_drive is not None, "rejected cli stop keeps the AI drive")

# --- C5: AI stop in human mode is rejected ------------------------------------
print("C5: AI stop: accepted in ai mode, rejected in human mode")
b = make_bridge(control_start={"drive": "human", "camera": "human"})
res = b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "ui"})
b.sent.clear()
res = b._dispatch({"cmd": "stop", "src": "brain"})
check(is_mode_reject(res) and b.sent == [], "brain stop in human mode rejected: %r" % res)
with b._active_drive_lock:
    check(b._active_drive == {"speed": 30, "steer": 0, "src": "ui", "class": "human"},
          "human drive untouched by the rejected AI stop: %r" % b._active_drive)
res = b._dispatch({"cmd": "stop", "src": "ui"})
check(res.get("ok") is True and wire(b.sent[-1]) == {"cmd": "stop"},
      "ui stop in human mode accepted: %r" % res)

b = make_bridge(control_start={"drive": "ai", "camera": "human"})
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
b.sent.clear()
res = b._dispatch({"cmd": "stop", "src": "brain"})
check(res.get("ok") is True and wire(b.sent[-1]) == {"cmd": "stop"},
      "brain stop in ai mode accepted (owner): %r" % res)
check(b._control["drive"] == "ai" and "control" not in res,
      "brain stop does not switch the mode (no control in reply): %r" % res)

# --- C6: control command ------------------------------------------------------
print("C6: control: ui only, validated; drive change stops, camera change does not")
for src in ("brain", "ai", "cli"):
    b = make_bridge(maintenance_start=True)
    res = b._dispatch({"cmd": "control", "drive": "ai", "src": src})
    check(is_mode_reject(res) and b.sent == [] and b._control["drive"] == "human",
          "control from src=%s rejected, mode unchanged: %r" % (src, res))

b = make_bridge()
for bad in ({"drive": "robot"}, {"camera": "AI"}, {"drive": None}):
    res = b._dispatch(dict(bad, cmd="control", src="ui"))
    check(res.get("ok") is False and "code" not in res and b.sent == []
          and b._control == {"drive": "human", "camera": "human"},
          "invalid control %r refused, nothing changed: %r" % (bad, res))

b = make_bridge()
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "ui"})
b.sent.clear()
res = b._dispatch({"cmd": "control", "drive": "ai", "src": "ui"})
check(res.get("ok") is True and res.get("control") == {"drive": "ai", "camera": "human"},
      "drive change accepted, reply carries control: %r" % res)
check(b.sent and wire(b.sent[-1]) == {"cmd": "stop"}, "drive change writes stop: %r" % b.sent)
with b._active_drive_lock:
    check(b._active_drive is None, "drive change clears the active drive: %r" % b._active_drive)
check(b.state.read().get("control") == {"drive": "ai", "camera": "human"},
      "drive change is published to the state store")
res = b._dispatch({"cmd": "drive", "speed": 10, "steer": 0, "src": "brain"})
check(res.get("ok") is True, "after the switch to ai, brain drive is accepted: %r" % res)

b = make_bridge()
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "ui"})
b.sent.clear()
res = b._dispatch({"cmd": "control", "camera": "ai", "src": "ui"})
check(res.get("ok") is True and res.get("control") == {"drive": "human", "camera": "ai"},
      "camera-only change accepted: %r" % res)
check(b.sent == [], "camera-only change writes no stop: %r" % b.sent)
with b._active_drive_lock:
    check(b._active_drive is not None, "camera-only change keeps the active drive")

b = make_bridge()
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "ui"})
b.sent.clear()
res = b._dispatch({"cmd": "control", "drive": "human", "src": "ui"})
check(res.get("ok") is True and b.sent == [],
      "setting the drive mode it already has writes nothing: %r %r" % (res, b.sent))

# --- C7: maintenance command --------------------------------------------------
print("C7: maintenance: ui only; off while cli drives stops the tank")
for src in ("brain", "ai", "cli"):
    b = make_bridge()
    res = b._dispatch({"cmd": "maintenance", "enabled": True, "src": src})
    check(is_mode_reject(res) and b._maintenance is False,
          "maintenance from src=%s rejected: %r" % (src, res))
b = make_bridge()
res = b._dispatch({"cmd": "maintenance", "enabled": "yes", "src": "ui"})
check(res.get("ok") is False and b._maintenance is False,
      "non-boolean enabled refused: %r" % res)

b = make_bridge()
res = b._dispatch({"cmd": "maintenance", "enabled": True, "src": "ui"})
check(res.get("ok") is True and res.get("maintenance") is True and b._maintenance is True,
      "maintenance on (ui): %r" % res)
check(b.state.read().get("maintenance") is True, "maintenance published to the state store")
res = b._dispatch({"cmd": "drive", "speed": 20, "steer": 0, "src": "cli"})
check(res.get("ok") is True, "cli drive accepted with maintenance on: %r" % res)
b.sent.clear()
res = b._dispatch({"cmd": "maintenance", "enabled": False, "src": "ui"})
check(res.get("ok") is True and res.get("maintenance") is False, "maintenance off: %r" % res)
check(b.sent and wire(b.sent[-1]) == {"cmd": "stop"},
      "maintenance off while cli drives writes stop: %r" % b.sent)
with b._active_drive_lock:
    check(b._active_drive is None, "cli drive cleared: %r" % b._active_drive)
res = b._dispatch({"cmd": "drive", "speed": 20, "steer": 0, "src": "cli"})
check(is_mode_reject(res), "cli drive rejected once maintenance is off: %r" % res)

b = make_bridge(maintenance_start=True)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "ui"})
b.sent.clear()
res = b._dispatch({"cmd": "maintenance", "enabled": False, "src": "ui"})
check(res.get("ok") is True and b.sent == [],
      "maintenance off while ui drives: no stop: %r %r" % (res, b.sent))
with b._active_drive_lock:
    check(b._active_drive is not None, "ui drive kept when maintenance goes off")

# --- C8: human timeout (500 ms) vs AI timeout (5000 ms) -----------------------
print("C8: human drive stops after 500 ms; AI drive after 5000 ms; both are failsafes")
b = make_bridge(control_start={"drive": "human", "camera": "human"})
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "ui"})
b.sent.clear()
b._check_command_timeout()
check(b.sent == [], "fresh human drive: no stop yet")
backdate_drive(b, 600)
b._check_command_timeout()
check(b.sent and wire(b.sent[-1]) == {"cmd": "drive", "speed": 0, "steer": 0},
      "human drive 600 ms without a refresh: stop written: %r" % b.sent)
with b._active_drive_lock:
    check(b._active_drive is None, "human drive cleared by the timeout")
check(b.state.read().get("command_timeout_fired") is True,
      "command_timeout_fired set for the human timeout")

b = make_bridge(control_start={"drive": "human", "camera": "human"}, maintenance_start=True)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "cli"})
b.sent.clear()
backdate_drive(b, 600)
b._check_command_timeout()
check(b.sent and wire(b.sent[-1]) == {"cmd": "drive", "speed": 0, "steer": 0},
      "cli (human source) drive also uses the 500 ms timeout: %r" % b.sent)

b = make_bridge(control_start={"drive": "ai", "camera": "human"})
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
b.sent.clear()
backdate_drive(b, 600)
b._check_command_timeout()
check(b.sent == [], "AI drive 600 ms without a refresh survives: %r" % b.sent)
with b._active_drive_lock:
    check(b._active_drive is not None, "AI drive still active after 600 ms")
backdate_drive(b, 4600)  # 5200 ms in total
b._check_command_timeout()
check(b.sent and wire(b.sent[-1]) == {"cmd": "drive", "speed": 0, "steer": 0},
      "AI drive 5200 ms without a refresh: stop written: %r" % b.sent)

b = make_bridge(control_start={"drive": "ai", "camera": "human"})
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
b.sent.clear()
backdate_drive(b, 600)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})  # refresh
b.sent.clear()
b._check_command_timeout()
check(b.sent == [], "a refresh resets the timeout (no stop written): %r" % b.sent)

# --- C9: race: brain drive blocked mid-send vs ui control drive=human ---------
print("C9: a brain drive blocked mid-send cannot be overtaken by a mode switch")
RACE_ROUNDS = 20
race_ok = True
for rnd in range(RACE_ROUNDS):
    b = make_bridge(control_start={"drive": "ai", "camera": "human"})
    lines_before = []
    entered = threading.Event()
    release = threading.Event()
    gate = {"armed": True}
    plain_send = b._send_line

    def gated(obj, _plain=plain_send, _gate=gate):
        is_brain_drive = (threading.current_thread().name == "race-brain"
                          and obj.get("cmd") == "drive" and obj.get("speed") != 0)
        if is_brain_drive and _gate["armed"]:
            _gate["armed"] = False
            entered.set()
            release.wait(timeout=5)  # bounded: a stuck test fails, it does not hang
        return _plain(obj)

    b._send_line = gated
    brain_out = {}
    ui_out = {}
    t_brain = threading.Thread(
        target=lambda: brain_out.update(r=b._dispatch({"cmd": "drive", "speed": 30, "steer": 0,
                                                        "src": "brain"})),
        name="race-brain", daemon=True)
    t_brain.start()
    got_entered = entered.wait(timeout=5)
    t_ui = threading.Thread(
        target=lambda: ui_out.update(r=b._dispatch({"cmd": "control", "drive": "human",
                                                     "src": "ui"})),
        name="race-ui", daemon=True)
    t_ui.start()
    t_ui.join(timeout=0.2)  # the switch must now wait for the brain drive's lock
    blocked = t_ui.is_alive()
    release.set()
    t_brain.join(timeout=5)
    t_ui.join(timeout=5)
    if not (got_entered and blocked and not t_brain.is_alive() and not t_ui.is_alive()):
        race_ok = False
        print("  round %d: entered=%s blocked=%s brain_alive=%s ui_alive=%s"
              % (rnd, got_entered, blocked, t_brain.is_alive(), t_ui.is_alive()))
        continue
    # The brain drive completes before the switch; the switch's stop comes last.
    drives_then_stop = [wire(x) for x in b.sent]
    if drives_then_stop != [{"cmd": "drive", "speed": 30, "steer": 0},
                            {"cmd": "stop"}]:
        race_ok = False
        print("  round %d: wire order %r" % (rnd, drives_then_stop))
    if not (brain_out.get("r", {}).get("ok") is True and ui_out.get("r", {}).get("ok") is True
            and ui_out["r"].get("control") == {"drive": "human", "camera": "human"}):
        race_ok = False
        print("  round %d: replies brain=%r ui=%r" % (rnd, brain_out.get("r"), ui_out.get("r")))
    with b._active_drive_lock:
        if b._active_drive is not None:
            race_ok = False
            print("  round %d: active drive left behind: %r" % (rnd, b._active_drive))
    # No brain drive can follow the switch.
    after = b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
    if not is_mode_reject(after) or len(b.sent) != 2:
        race_ok = False
        print("  round %d: a brain drive after the switch: %r %r" % (rnd, after, b.sent))
check(race_ok, "%d rounds: stop is the last line, no brain drive follows, switch never blocked"
      % RACE_ROUNDS)

# Reverse order: the switch arrives first, the brain drive second. The brain
# drive must be rejected and must not reach the wire.
b = make_bridge(control_start={"drive": "ai", "camera": "human"})
res = b._dispatch({"cmd": "control", "drive": "human", "src": "ui"})
b.sent.clear()
res = b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
check(is_mode_reject(res) and b.sent == [], "brain drive after the switch: rejected: %r" % res)

# --- C10: the rejection log is rate limited -----------------------------------
print("C10: rejections are logged at info, at most about once a second")
b = make_bridge()
logcap.records.clear()
for _ in range(10):
    b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
infos = [r for r in logcap.records if r.levelno == logging.INFO and "rejected" in r.getMessage()]
check(1 <= len(infos) <= 2, "10 rejected drives log %d info line(s)" % len(infos))

# --- C12: state.json matches the in-memory mode even when the write raises ----
print("C12: a failed stop write still publishes the new control state")


def state_file_of(bridge):
    import json
    bridge.state.flush()  # the state file is only written on a flush (issue #143)
    with open(bridge.cfg["state_file"]) as f:
        return json.load(f)


def raising_send(obj):
    raise OSError("serial write failed (C12)")


b = make_bridge(control_start={"drive": "ai", "camera": "ai"}, maintenance_start=True)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
b._send_line = raising_send
raised = None
try:
    b._dispatch({"cmd": "control", "drive": "human", "src": "ui"})
except OSError as e:
    raised = e
check(raised is not None, "control drive=human: the write error propagates")
check(b._control["drive"] == "human", "in-memory drive mode is human")
check(state_file_of(b).get("control", {}).get("drive") == "human",
      "state.json shows drive human after the failed write: %r" % state_file_of(b).get("control"))

b = make_bridge(control_start={"drive": "ai", "camera": "ai"}, maintenance_start=False)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "brain"})
b._send_line = raising_send
raised = None
try:
    b._dispatch({"cmd": "stop", "src": "ui"})  # kill switch
except OSError as e:
    raised = e
check(raised is not None, "kill switch: the write error propagates")
check(state_file_of(b).get("control") == {"drive": "human", "camera": "ai"},
      "kill switch: state.json shows drive human, camera ai: %r" % state_file_of(b).get("control"))

b = make_bridge(control_start={"drive": "human", "camera": "human"}, maintenance_start=True)
b._dispatch({"cmd": "drive", "speed": 30, "steer": 0, "src": "cli"})
b._send_line = raising_send
try:
    b._dispatch({"cmd": "maintenance", "enabled": False, "src": "ui"})
except OSError:
    pass
check(state_file_of(b).get("maintenance") is False,
      "maintenance off with a failed stop write: state.json shows maintenance false")

# --- state is always allowed --------------------------------------------------
print("C11: state is allowed from every source")
b = make_bridge()
b._publish_control()  # start() does this on startup
for src in ("brain", "ai", "ui", "cli"):
    res = b._dispatch({"cmd": "state", "src": src})
    check("control" in res and "maintenance" in res, "state from src=%s: %r" % (src, sorted(res)[:3]))

print()
mod.log.removeHandler(logcap)
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge control-mode (issue #193) checks passed")
