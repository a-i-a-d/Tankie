#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py — issue #56, #178, #181.
#
# Stubs the third-party deps (serial, yaml), then loads the REAL bridge.py.
#
#   - set_wifi (save / reset) is acked by the ESP (issue #178): the reply is
#     ok:true only after the ESP's ack; an ESP error (missing / range /
#     overflow) is ok:false with the ESP's code and field; no ack in time is
#     ok:false; a link drop after the ack still gives ok:true.
#   - the password never reaches the reply, the logs or state.json.
#   - ssid / pass go out as raw UTF-8 (no \u escapes); control characters and
#     an over-long line are refused before anything is written.
#   - the ack is awaited outside _mode_lock.
#   - gating is unchanged: ui, or cli with maintenance; never brain or ai.
#   - get_wifi returns the ESP's wifi reply (ssid/mode/ip, no password); a
#     timeout is ok:false; reboot keeps its fire-and-forget reply (issue #199).
#
# Usage: python3 tests/bridge_wifi_harness.py
import importlib.util
import io
import json
import logging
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

sandbox = tempfile.mkdtemp(prefix="tankie_bridge_wifi_")
SECRET = "Hunter2-Geheim!"          # the WiFi password used in these tests
SSID = "Caf\u00e9-Netz"             # non-ASCII SSID (issue #178)
RESET_NOTE = "config stored \u2014 ESP will reboot to apply"

# Capture every log record at DEBUG, to check the password never reaches them.
log_buf = io.StringIO()
log_handler = logging.StreamHandler(log_buf)
log_handler.setLevel(logging.DEBUG)
logging.getLogger().addHandler(log_handler)
logging.getLogger().setLevel(logging.DEBUG)
logging.getLogger("tankie-bridge").setLevel(logging.DEBUG)

sent = []   # lines handed to _send_line() by the capturing bridges


def wire(obj):
    """The command as the ESP sees it, without the request id (issue #137)."""
    return {k: v for k, v in obj.items() if k != "id"}


def make_bridge(tag="main", real_send=False, ack_timeout_ms=100):
    """A bridge with maintenance on (src-less commands count as cli).

    real_send=False: _send_line() records the line in `sent` and acks it.
    real_send=True:  the real _send_line() runs and writes to b._serial, which
                     the test sets (an EspSerial below).
    """
    cfg = dict(mod.DEFAULTS)
    cfg["state_file"] = os.path.join(sandbox, tag + "-state.json")
    cfg["socket_path"] = os.path.join(sandbox, tag + ".sock")
    cfg["ack_timeout_ms"] = ack_timeout_ms
    cfg["maintenance_start"] = True
    b = mod.Bridge(cfg)
    if not real_send:
        def _capture(obj):
            sent.append(obj)
            # The ESP acks every command it accepts, echoing its id (#137).
            b._on_ack({"type": "ack", "seq": 1, "id": obj.get("id")})
            return True
        b._send_line = _capture
    return b


class EspSerial:
    """Stand-in for pyserial that answers each written line like the firmware.

    It records the raw bytes of every write. mode is "ack", "silent" or
    ("error", code, field). A line with an id gets its reply with that id.
    drop_after_ack simulates the reboot: the link goes away once the ack is in.
    on_write (optional) is called after each write.
    """

    def __init__(self, bridge, mode="ack", drop_after_ack=False, on_write=None):
        self.bridge = bridge
        self.mode = mode
        self.drop_after_ack = drop_after_ack
        self.on_write = on_write
        self.raw = []

    def write(self, data):
        self.raw.append(data)
        obj = json.loads(data.decode("utf-8"))
        if self.mode != "silent":
            msg = {"seq": 1, "id": obj.get("id")}
            if self.mode == "ack":
                self.bridge._on_ack(dict(msg, type="ack"))
                if self.drop_after_ack:
                    self.bridge._serial = None   # the ESP is rebooting
            else:
                _, code, field = self.mode
                self.bridge._on_error(dict(msg, type="error", code=code, field=field))
        if self.on_write:
            self.on_write()

    def flush(self):
        pass

    def last_obj(self):
        return json.loads(self.raw[-1].decode("utf-8")) if self.raw else None


def real_bridge(tag, mode="ack", drop_after_ack=False, ack_timeout_ms=100):
    """A bridge whose real _send_line writes to an EspSerial in `mode`."""
    b = make_bridge(tag, real_send=True, ack_timeout_ms=ack_timeout_ms)
    esp = EspSerial(b, mode=mode, drop_after_ack=drop_after_ack)
    b._serial = esp
    return b, esp


b = make_bridge()

# --- T1: set_wifi (save) sends the line and is acked --------------------------
print("T1: set_wifi (save) dispatches the NDJSON line and the ESP acks it")
sent.clear()
res = b._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": "hunter2",
                   "ip": "192.168.178.126", "gateway": "192.168.178.1"})
check(res == {"ok": True, "note": RESET_NOTE}, "set_wifi ok (exact reply): " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "set_wifi", "ssid": "tankie-lan",
                                  "pass": "hunter2", "ip": "192.168.178.126",
                                  "gateway": "192.168.178.1"},
      "set_wifi line: " + repr(sent))
check(isinstance(sent[-1].get("id"), int), "the line carries an integer id (#137)")

# --- T2: set_wifi with only ssid+pass ---------------------------------------
print("T2: set_wifi (ssid+pass only) omits ip/gateway")
sent.clear()
res = b._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": "hunter2"})
check(res.get("ok") is True, "ok: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "set_wifi", "ssid": "tankie-lan", "pass": "hunter2"},
      "line omits ip/gateway: " + repr(sent))

# --- T3: set_wifi (reset) ----------------------------------------------------
print("T3: set_wifi (reset) sends the reset line and is acked")
sent.clear()
res = b._dispatch({"cmd": "set_wifi", "reset": True})
check(res == {"ok": True, "note": RESET_NOTE}, "ok: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "set_wifi", "reset": True},
      "reset line: " + repr(sent))

# --- T4: set_wifi missing ssid -> error, no line ----------------------------
print("T4: set_wifi without ssid (and without reset) is an error")
sent.clear()
res = b._dispatch({"cmd": "set_wifi"})
check(res.get("ok") is False and "error" in res, "error returned: " + repr(res))
check(len(sent) == 0, "no line sent: " + repr(sent))

# --- T5: get_wifi returns the ESP's wifi reply (issue #199 part 2) ----------
print("T5: get_wifi returns the ESP's wifi reply (ssid, mode, ip; no password)")
sent.clear()
bg = make_bridge("wifi-get", ack_timeout_ms=300)


def _answer_wifi(obj):
    # The firmware's wifi line has no id; the reader gets it like any other line.
    sent.append(obj)
    bg._on_wifi({"type": "wifi", "ssid": SSID, "mode": "sta", "ip": "192.168.178.126"})
    return True


bg._send_line = _answer_wifi
res = bg._dispatch({"cmd": "get_wifi"})
check(res == {"ok": True, "ssid": SSID, "mode": "sta", "ip": "192.168.178.126"},
      "get_wifi returns the data: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "get_wifi"}, "get_wifi line: " + repr(sent))
check(bg._wifi_waiter is None, "waiter cleared after the reply")

print("T5b: a wifi reply that carries extra fields (e.g. a password) is cut down")
b2 = make_bridge("wifi-extra", ack_timeout_ms=300)


def _answer_wifi_extra(obj):
    b2._on_wifi({"type": "wifi", "ssid": "n", "mode": "ap", "ip": "10.0.0.1",
                 "password": SECRET})
    return True


b2._send_line = _answer_wifi_extra
res = b2._dispatch({"cmd": "get_wifi"})
check(res.get("ok") is True and set(res) == {"ok", "ssid", "mode", "ip"},
      "only ssid/mode/ip returned: " + repr(res))
check(SECRET not in repr(res), "password not in the reply")

print("T5c: no wifi reply -> ok:false after the timeout; a late reply is ignored")
b3 = make_bridge("wifi-timeout", ack_timeout_ms=100)
b3._send_line = lambda obj: True          # the ESP stays silent
t0 = time.monotonic()
res = b3._dispatch({"cmd": "get_wifi"})
elapsed = time.monotonic() - t0
check(res.get("ok") is False and "no wifi reply" in res.get("error", ""), "timeout reply: " + repr(res))
check(0.05 <= elapsed < 2.0, "waited about the ack timeout: %.3fs" % elapsed)
check(b3._wifi_waiter is None, "waiter cleared after the timeout")
b3._on_wifi({"type": "wifi", "ssid": "late", "mode": "sta", "ip": "10.0.0.2"})  # no waiter: ignored
check(b3._wifi_waiter is None, "late reply does not create a waiter")

print("T5d: get_wifi does not disturb an acked command (set_wifi still acked)")
b4 = make_bridge("wifi-mix", ack_timeout_ms=300)
b4._send_line = lambda obj: True          # get_wifi times out, ack is never sent
res = b4._dispatch({"cmd": "get_wifi"})
check(res.get("ok") is False, "get_wifi timed out: " + repr(res))
# A keep-alive style ack (no id) and a stray wifi line must not confirm set_wifi.
b4._on_ack({"type": "ack", "seq": 9})
res = b4._dispatch({"cmd": "set_wifi", "reset": True, "src": "ui"})
check(res.get("ok") is False and "no ack" in res.get("error", ""),
      "set_wifi still needs its own ack: " + repr(res))

print("T5e: get_wifi is refused from brain/ai, nothing is sent")
sent.clear()
gate = make_bridge("wifi-gate")
res = gate._dispatch({"cmd": "get_wifi", "src": "brain"})
check(res.get("ok") is False and res.get("code") == "mode", "brain refused: " + repr(res))
res = gate._dispatch({"cmd": "get_wifi", "src": "ai"})
check(res.get("ok") is False and res.get("code") == "mode", "ai refused: " + repr(res))
check(len(sent) == 0, "no line sent for refused sources: " + repr(sent))

# --- T6: reboot --------------------------------------------------------------
print("T6: reboot dispatches the reboot line (fire-and-forget)")
sent.clear()
res = b._dispatch({"cmd": "reboot"})
check(res.get("ok") is True, "ok: " + repr(res))
check(sent and wire(sent[-1]) == {"cmd": "reboot"}, "reboot line: " + repr(sent))

# --- T7: unknown command still errors ---------------------------------------
print("T7: unknown command still errors")
res = b._dispatch({"cmd": "fly"})
check("error" in res, "unknown cmd error: " + repr(res))

# --- A: the ESP's ack / error / silence (issue #178 / #181) -------------------
print("A1: ESP ack -> ok:true (the real write path)")
rb, esp = real_bridge("ack", mode="ack")
res = rb._dispatch({"cmd": "set_wifi", "ssid": SSID, "pass": SECRET})
check(res == {"ok": True, "note": RESET_NOTE}, "ok after the ack: " + repr(res))

print("A2: ESP error -> ok:false with the ESP's code and field, no password")
for code, field in (("missing", "ssid"), ("range", "pass"), ("range", "ip"),
                    ("overflow", None)):
    rb, esp = real_bridge("err-%s-%s" % (code, field), mode=("error", code, field))
    res = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET,
                        "ip": "192.168.178.126"})
    label = "%s/%s" % (code, field)
    check(res.get("ok") is False and res.get("code") == code and res.get("field") == field,
          "%s: ok:false with code and field: %r" % (label, res))
    check(res.get("error", "").startswith("ESP rejected set_wifi"),
          "%s: error names the command and the ESP's code" % label)
    check(SECRET not in json.dumps(res), "%s: the reply has no password" % label)

print("A3: no ack in time -> ok:false (not confirmed)")
rb, esp = real_bridge("silent", mode="silent", ack_timeout_ms=100)
res = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET})
check(res.get("ok") is False and "no ack" in res.get("error", ""),
      "timeout reply: " + repr(res))
# Issue #199 (part 2): the bridge's own "timeout" code (not an ESP error code).
check(res.get("code") == "timeout", "a timeout is coded 'timeout' (no ESP error code): " + repr(res))

print("A4: the link drops after a successful ack (the reboot) -> still ok:true")
rb, esp = real_bridge("drop", mode="ack", drop_after_ack=True)
res = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET})
check(res == {"ok": True, "note": RESET_NOTE}, "ok despite the drop: " + repr(res))
check(rb._serial is None, "the link really went away after the ack")

print("A5: the link is down before the write -> ok:false, nothing waited for")
rb = make_bridge("down", real_send=True)
rb._serial = None
res = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET})
check(res.get("ok") is False and "serial link down" in res.get("error", ""),
      "link-down reply: " + repr(res))

# --- W: UTF-8 on the wire, refusals before sending (issue #178) --------------
print("W1: a non-ASCII SSID goes out as raw UTF-8, not \\u escapes")
rb, esp = real_bridge("utf8", mode="ack")
res = rb._dispatch({"cmd": "set_wifi", "ssid": SSID, "pass": "Gr\u00fc\u00dfe!42"})
check(res.get("ok") is True, "ok: " + repr(res))
raw = esp.raw[-1] if esp.raw else b""
check(SSID.encode("utf-8") in raw and "Gr\u00fc\u00dfe!42".encode("utf-8") in raw,
      "the SSID and pass are raw UTF-8 bytes on the wire: " + repr(raw))
check(b"\\u" not in raw, "no \\u escapes in the line")
check(raw.endswith(b"\n") and raw.count(b"\n") == 1, "exactly one newline, at the end")
check(esp.last_obj() is not None and esp.last_obj()["ssid"] == SSID,
      "the line decodes back to the SSID")

print("W2: quote and backslash are escaped the way the firmware decodes")
rb, esp = real_bridge("quote", mode="ack")
res = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": 'a"b\\c'})
check(res.get("ok") is True, "ok: " + repr(res))
check(esp.raw and b'"pass":"a\\"b\\\\c"' in esp.raw[-1],
      "pass is encoded as a\\\"b\\\\c: " + repr(esp.raw[-1] if esp.raw else None))
check(esp.last_obj()["pass"] == 'a"b\\c', "decodes back to the same password")

print("W3: control characters are refused before anything is written")
BAD = [
    ("tab in ssid", {"ssid": "tank\tie", "pass": SECRET}, "ssid"),
    ("DEL in pass", {"ssid": "tankie-lan", "pass": "pa\x7fss"}, "pass"),
    ("newline in pass", {"ssid": "tankie-lan", "pass": "pass\nword1"}, "pass"),
    ("NUL in ssid", {"ssid": "tank\x00ie", "pass": SECRET}, "ssid"),
    ("CR in ip", {"ssid": "tankie-lan", "pass": SECRET, "ip": "192.168.1.1\r"}, "ip"),
]
for label, fields, field in BAD:
    rb, esp = real_bridge("ctl-" + field, mode="ack")
    res = rb._dispatch(dict({"cmd": "set_wifi"}, **fields))
    check(res.get("ok") is False and res.get("code") == "range" and res.get("field") == field,
          "%s refused: %r" % (label, res))
    check(esp.raw == [], "%s: nothing written to the serial port" % label)
    # The reply is the fixed message for the field: it cannot carry the value.
    check(res.get("error") == "set_wifi: %s must not contain control characters" % field,
          "%s: the reply names no value: %r" % (label, res.get("error")))

print("W4: a non-string field is refused before anything is written")
rb, esp = real_bridge("type", mode="ack")
res = rb._dispatch({"cmd": "set_wifi", "ssid": 12345, "pass": SECRET})
check(res.get("ok") is False and res.get("field") == "ssid", "refused: " + repr(res))
check(esp.raw == [], "nothing written")

print("W5: an over-long line is refused before anything is written")
rb, esp = real_bridge("long-utf8", mode="ack")
res = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan",
                    "pass": "\u00e4" * 130})          # 260 bytes of UTF-8
check(res.get("ok") is False and res.get("code") == "overflow" and "error" in res,
      "overflow reply: " + repr(res))
check(esp.raw == [], "nothing written for an over-long line")
check(res.get("error") == "set_wifi: the line is over 255 bytes after encoding "
                         "(ssid/pass too long)", "the reply is the fixed overflow message")

rb, esp = real_bridge("long-ascii", mode="ack")
res = rb._dispatch({"cmd": "set_wifi", "ssid": "a" * 250, "pass": SECRET})
check(res.get("code") == "overflow" and esp.raw == [], "250-byte ssid: overflow, not sent")

rb, esp = real_bridge("fits", mode="ack")
res = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan",
                    "pass": "\u00e4" * 64})           # 128 bytes: fits
check(res.get("ok") is True and len(esp.raw) == 1,
      "a 128-byte UTF-8 password fits and is sent: " + repr(res))

# --- L: the ack wait is outside _mode_lock (lock order, issue #193) ----------
print("L1: _mode_lock is free while the bridge waits for the ack")
holder = {}
wrote = threading.Event()
rb = make_bridge("lockfree", real_send=True, ack_timeout_ms=1000)
rb._serial = EspSerial(rb, mode="silent", on_write=wrote.set)


def run_set_wifi():
    holder["res"] = rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET})


t = threading.Thread(target=run_set_wifi)
t.start()
check(wrote.wait(5), "the line was written")
got = rb._mode_lock.acquire(timeout=0.2)   # the wait lasts 1 s: the lock must be free
if got:
    rb._mode_lock.release()
check(got, "the mode lock is free during the ack wait")
t.join(5)
check(holder.get("res", {}).get("ok") is False, "silent ESP -> ok:false after the wait")

# --- G: gating is unchanged (issue #193) -------------------------------------
print("G1: brain and ai are rejected with code mode, nothing written")
for src in ("brain", "ai"):
    sent.clear()
    res = b._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET, "src": src})
    check(res.get("ok") is False and res.get("code") == "mode", "src=%s: %r" % (src, res))
    check(sent == [], "src=%s: nothing sent" % src)
    res = b._dispatch({"cmd": "set_wifi", "reset": True, "src": src})
    check(res.get("ok") is False and res.get("code") == "mode" and sent == [],
          "src=%s reset: rejected, nothing sent" % src)

print("G2: cli without maintenance is rejected; cli with maintenance and ui are allowed")
b._maintenance = False
sent.clear()
res = b._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "src": "cli"})
check(res.get("ok") is False and res.get("code") == "mode" and sent == [],
      "cli without maintenance: %r" % res)
b._maintenance = True
res = b._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "src": "cli"})
check(res.get("ok") is True, "cli with maintenance: %r" % res)
res = b._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "src": "ui"})
check(res.get("ok") is True, "ui: %r" % res)

print("G3: a rejected set_wifi does not touch last_command")
rb, esp = real_bridge("gate-state", mode="ack")
rb.state.update(last_command={"cmd": "drive"})
rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET, "src": "ai"})
check(rb.state.read().get("last_command") == {"cmd": "drive"},
      "last_command untouched by a rejected command: " + repr(rb.state.read().get("last_command")))
check(esp.raw == [], "nothing written for the rejected command")

# --- S: no secret in the logs or state.json (issue #178) ---------------------
print("S1: the password is absent from the logs and from state.json")
rb, esp = real_bridge("secrets", mode=("error", "range", "pass"))
rb._dispatch({"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET})
rb.state.flush()  # the state file is only written on a flush (issue #143)
with open(rb.state.path) as f:
    state_text = f.read()
logs = log_buf.getvalue()
check(SECRET not in logs, "password not in the captured logs")
check(SECRET not in state_text, "password not in state.json")
check("cmd=set_wifi" in logs, "the command name is logged (without its values)")
state = json.loads(state_text)
check(state.get("last_command") == {"cmd": "set_wifi", "reset": False},
      "last_command is only the command name and reset flag: " + repr(state.get("last_command")))

print()
logging.getLogger().removeHandler(log_handler)
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all bridge set_wifi/get_wifi/reboot checks passed")
