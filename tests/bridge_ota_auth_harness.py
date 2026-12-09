#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py - issue #201 (set_ota_auth).
#
# Loads the REAL bridge.py (serial and yaml are stubbed) and checks:
#
#   - gating: ui ok, cli with maintenance ok, cli without maintenance rejected,
#     brain and ai sources rejected (nothing is written to the ESP then)
#   - the forwarded line has exactly cmd / user / password / id (no src, no
#     extra keys), and the reply is {"ok": true} with no password in it
#   - the id-correlated ack path: an ESP error (code=range) is an ok:false
#     reply, and a missing ack is an ok:false reply after the timeout
#   - the password never reaches the log (captured at DEBUG) nor state.json
#     (last_command is only {"cmd": "set_ota_auth"})
#
# Usage: python3 tests/bridge_ota_auth_harness.py
import importlib.util
import io
import json
import logging
import os
import sys
import tempfile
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

sandbox = tempfile.mkdtemp(prefix="tankie_bridge_ota_")
SECRET = "hunter22-S3cret!"
USER = "alice"

# Capture every log record of the bridge (and root) at DEBUG.
log_buf = io.StringIO()
handler = logging.StreamHandler(log_buf)
handler.setLevel(logging.DEBUG)
logging.getLogger().addHandler(handler)
logging.getLogger().setLevel(logging.DEBUG)
logging.getLogger("tankie-bridge").setLevel(logging.DEBUG)

sent = []
ESP_REPLY = {"mode": "ack"}   # "ack" | "range" | "silent"


def make_bridge(tag):
    cfg = dict(mod.DEFAULTS)
    cfg["state_file"] = os.path.join(sandbox, tag + "-state.json")
    cfg["socket_path"] = os.path.join(sandbox, tag + ".sock")
    cfg["ack_timeout_ms"] = 50
    # src-less commands count as cli; maintenance on for the admin tests.
    cfg["maintenance_start"] = True
    b = mod.Bridge(cfg)

    def _capture(obj):
        sent.append(obj)
        if ESP_REPLY["mode"] == "ack":
            b._on_ack({"type": "ack", "seq": 1, "id": obj.get("id")})
        elif ESP_REPLY["mode"] == "range":
            b._on_error({"type": "error", "seq": 1, "code": "range",
                         "field": "password", "id": obj.get("id")})
        return True
    b._send_line = _capture
    return b


b = make_bridge("main")

# --- gating -----------------------------------------------------------------
print("G1: ui is allowed")
sent.clear()
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": SECRET, "src": "ui"})
check(res == {"ok": True}, "ui reply is exactly {ok: true}: " + repr(res))
check(len(sent) == 1, "one line sent to the ESP")

print("G2: cli with maintenance on is allowed")
sent.clear()
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": SECRET, "src": "cli"})
check(res == {"ok": True}, "cli+maintenance reply: " + repr(res))
check(len(sent) == 1, "line sent for cli+maintenance")

print("G3: cli without maintenance is rejected")
mod_maint = b._maintenance
b._maintenance = False
sent.clear()
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": SECRET, "src": "cli"})
check(res.get("ok") is False and res.get("code") == "mode", "rejected: " + repr(res))
check(sent == [], "nothing sent to the ESP")
b._maintenance = mod_maint

print("G4: brain and ai are rejected, even with maintenance on")
for src in ("brain", "ai"):
    sent.clear()
    res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": SECRET, "src": src})
    check(res.get("ok") is False and res.get("code") == "mode", "src=%s rejected: %r" % (src, res))
    check(sent == [], "src=%s: nothing sent" % src)

print("G5: a non-string user or password is an error, nothing sent")
sent.clear()
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": 1234, "src": "ui"})
check(res.get("ok") is False and "error" in res, "error: " + repr(res))
check(sent == [], "nothing sent")

# --- the forwarded line -----------------------------------------------------
print("F1: the forwarded line has exactly cmd/user/password/id")
sent.clear()
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": SECRET,
                   "src": "ui", "extra": "x", "seq": 99})
check(len(sent) == 1, "one line")
line = sent[0] if sent else {}
check(set(line.keys()) == {"cmd", "user", "password", "id"}, "keys: " + repr(sorted(line)))
check(line.get("cmd") == "set_ota_auth" and line.get("user") == USER
      and line.get("password") == SECRET and isinstance(line.get("id"), int),
      "values: " + repr(line))

# --- ack path ---------------------------------------------------------------
print("A1: an ESP range error is ok:false and names no value")
ESP_REPLY["mode"] = "range"
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": SECRET, "src": "ui"})
check(res.get("ok") is False and "range" in res.get("error", ""), "error reply: " + repr(res))
check(SECRET not in json.dumps(res), "error reply has no password")
ESP_REPLY["mode"] = "ack"

print("A2: no ack in time is ok:false")
ESP_REPLY["mode"] = "silent"
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": SECRET, "src": "ui"})
check(res.get("ok") is False and "no ack" in res.get("error", ""), "timeout reply: " + repr(res))
ESP_REPLY["mode"] = "ack"

# --- printable ASCII only (issue #201 review) --------------------------------
print("P1: non-ASCII and control characters are refused before anything is sent")
BAD = [
    ("non-ASCII password", USER, "p\u00e4ssword"),
    ("tab in password", USER, "pass\tword"),
    ("newline in password", USER, "pass\nword1"),
    ("DEL in password", USER, "pass\x7fword"),
    ("non-ASCII user", "\u00e4lice", SECRET),
    ("control char in user", "al\x01ce", SECRET),
]
for label, bad_user, bad_pass in BAD:
    sent.clear()
    res = b._dispatch({"cmd": "set_ota_auth", "user": bad_user,
                       "password": bad_pass, "src": "ui"})
    check(res.get("ok") is False and "printable ASCII" in res.get("error", ""),
          "%s refused: %r" % (label, res))
    check(sent == [], "%s: nothing sent to the serial port" % label)
    check(bad_pass not in res.get("error", "") and bad_user not in res.get("error", ""),
          "%s: the error names no value" % label)

print("P2: quote and backslash are printable and pass through unchanged")
sent.clear()
res = b._dispatch({"cmd": "set_ota_auth", "user": USER, "password": 'a"b\\c', "src": "ui"})
check(res == {"ok": True}, "accepted: " + repr(res))
check(sent and sent[-1].get("password") == 'a"b\\c', "forwarded unchanged: " + repr(sent))

# --- no password in logs or state -------------------------------------------
print("L1: the password is absent from the logs and from state.json")
state_path = b.state.path
b.state.flush()  # the state file is only written on a flush (issue #143)
with open(state_path) as f:
    state_text = f.read()
logs = log_buf.getvalue()
check(SECRET not in logs, "password not in captured logs")
check("cmd=set_ota_auth" in logs, "the command itself is logged (without its values)")
check(SECRET not in state_text, "password not in state.json")
state = json.loads(state_text)
check(state.get("last_command") == {"cmd": "set_ota_auth"},
      "last_command is only the command name: " + repr(state.get("last_command")))

print()
logging.getLogger().removeHandler(handler)
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge set_ota_auth checks passed")
