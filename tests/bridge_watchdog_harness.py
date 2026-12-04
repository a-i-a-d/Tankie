#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/bridge.py — issue #194 (systemd watchdog).
#
# Stubs the third-party deps (serial, yaml), then loads the REAL bridge.py and
# checks the sd_notify path against a fake NOTIFY_SOCKET (a temporary AF_UNIX
# SOCK_DGRAM socket that the test reads):
#
#   W1. READY=1 is sent exactly once by start(), after the socket is listening
#       and before the threads (so no WATCHDOG=1 comes first); STOPPING=1 is
#       sent by stop().
#   W2. WATCHDOG=1 pings while the REAL _writer_loop runs, at most one per
#       interval (WATCHDOG_USEC / 2).
#   W3. Pings stop when the socket thread is dead (a control run with live
#       threads pings first, so the silence is not a vacuous pass).
#   W4. Pings stop when the reader thread is dead.
#   W5. Pings stop when the writer loop is stuck in a serial write.
#   W6. No-op without NOTIFY_SOCKET: no datagram, no exception, the writer runs.
#   W7. The abstract-namespace form (leading "@") is delivered.
#   W8. sd_notify never raises when the socket is gone or is not a socket, and
#       the writer loop keeps sending keep-alives.
#   W9. The ping takes no bridge lock: it completes while every lock is held.
#   W10. The interval and WATCHDOG_PID rules of watchdog_interval_s().
#
# Socket paths must stay under the 108-byte AF_UNIX limit, so the sandbox is
# created directly in the temp dir (TANKIE_HARNESS_TMP overrides it).
#
# Usage: python3 tests/bridge_watchdog_harness.py
import atexit
import contextlib
import importlib.util
import logging
import os
import shutil
import signal
import socket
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

# The bridge logs every ESP read error when there is no serial port (this
# harness has none). Keep the output to the PASS/FAIL lines.
logging.getLogger("tankie-bridge").setLevel(logging.CRITICAL)

SANDBOX = tempfile.mkdtemp(prefix="wd", dir=os.environ.get("TANKIE_HARNESS_TMP") or None)
# Also removed when the run dies early (an uncaught error), not only at the end.
atexit.register(shutil.rmtree, SANDBOX, True)
KEEPALIVE_MS = 20
NOTIFY_KEYS = ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")


def short_path(name):
    p = os.path.join(SANDBOX, name)
    if len(p.encode()) >= 108:
        raise SystemExit("socket path too long for AF_UNIX: %s" % p)
    return p


@contextlib.contextmanager
def notify_env(**kv):
    """Set the systemd notify variables for one scenario, then restore them."""
    saved = {k: os.environ.get(k) for k in NOTIFY_KEYS}
    for k in NOTIFY_KEYS:
        os.environ.pop(k, None)
    for k, v in kv.items():
        os.environ[k] = str(v)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class FakeNotify:
    """A bound SOCK_DGRAM socket that plays systemd's notify socket."""

    def __init__(self, address):
        self.address = address
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(address)
        self.sock.setblocking(False)

    def drain(self):
        out = []
        while True:
            try:
                out.append(self.sock.recv(4096).decode())
            except BlockingIOError:
                return out

    def close(self):
        self.sock.close()
        with contextlib.suppress(OSError):
            os.unlink(self.address)


def make_bridge(sock_name="b.sock", **overrides):
    cfg = dict(mod.DEFAULTS)
    cfg["state_file"] = short_path("state.json")
    cfg["socket_path"] = short_path(sock_name)
    cfg["keepalive_ms"] = KEEPALIVE_MS
    cfg["ack_timeout_ms"] = 10
    cfg["auto_profile"] = {"enabled": False}
    cfg["maintenance_start"] = True
    cfg.update(overrides)
    b = mod.Bridge(cfg)
    b.sent = []
    b._send_line = lambda obj: (b.sent.append(obj), True)[1]  # no real serial
    return b


def live_thread(b):
    """A thread that stays alive until the bridge stops (a healthy monitored thread)."""
    t = threading.Thread(target=b._stop.wait, daemon=True)
    t.start()
    return t


def dead_thread():
    t = threading.Thread(target=lambda: None, daemon=True)
    t.start()
    t.join()
    return t


def run_writer(b, seconds):
    """Run the REAL _writer_loop thread for `seconds`, then stop it."""
    t = threading.Thread(target=b._writer_loop, daemon=True)
    t.start()
    time.sleep(seconds)
    b._stop.set()
    t.join(timeout=2.0)
    return not t.is_alive()


def pings(msgs):
    return [m for m in msgs if m == "WATCHDOG=1"]


# --- W1: READY once, after the socket listens; STOPPING on stop() -----------
print("W1: READY=1 once after start(); STOPPING=1 on stop()")
notify_path = short_path("n.sock")
fake = FakeNotify(notify_path)
with notify_env(NOTIFY_SOCKET=notify_path, WATCHDOG_USEC=60000000):
    b = make_bridge("w1.sock")
    b._open_serial = lambda: None  # no serial port in the harness
    order = []
    real_notify = mod.sd_notify

    def recording_notify(state):
        if state == "READY=1":
            # READY must come after the socket is bound and listening.
            order.append(("READY", os.path.exists(b.cfg["socket_path"]),
                          b._writer_thread.is_alive()))
        return real_notify(state)

    mod.sd_notify = recording_notify
    try:
        b.start()
        msgs = fake.drain()
        check(msgs.count("READY=1") == 1,
              "READY=1 sent exactly once by start(): %r" % msgs)
        check(order == [("READY", True, False)],
              "READY sent after the socket file exists and before the threads start: %r" % order)
        check(msgs[:1] == ["READY=1"],
              "READY=1 is the first datagram, before any WATCHDOG=1: %r" % msgs)
        b.stop()
        msgs = fake.drain()
        check("STOPPING=1" in msgs, "STOPPING=1 sent by stop(): %r" % msgs)
        check(not os.path.exists(b.cfg["socket_path"]),
              "stop() removes the socket file (nothing left for a restart to clean)")
    finally:
        mod.sd_notify = real_notify

# --- W2: pings while the writer loop runs, rate-limited -----------------------
print("W2: WATCHDOG=1 pings from the writer loop, at most one per interval")
INTERVAL_S = 0.1
with notify_env(NOTIFY_SOCKET=notify_path, WATCHDOG_USEC=int(INTERVAL_S * 2e6)):
    b = make_bridge("w2.sock")
    fake.drain()
    t0 = time.monotonic()
    check(run_writer(b, 0.6), "writer thread exited after stop")
    elapsed = time.monotonic() - t0
    got = len(pings(fake.drain()))
    check(got >= 3, "healthy writer loop pings (%d pings in %.2f s)" % (got, elapsed))
    check(got <= int(elapsed / INTERVAL_S) + 2,
          "pings are rate-limited to the interval (%d pings, interval %.2f s)" % (got, INTERVAL_S))

# --- W3: socket thread dead -> pings stop -------------------------------------
print("W3: socket thread dead -> no pings (control: live threads ping)")
with notify_env(NOTIFY_SOCKET=notify_path, WATCHDOG_USEC=int(INTERVAL_S * 2e6)):
    b = make_bridge("w3.sock")
    b._reader_thread = live_thread(b)
    b._socket_thread = live_thread(b)
    fake.drain()
    run_writer(b, 0.4)
    control = len(pings(fake.drain()))
    check(control >= 2, "control: live reader and socket threads ping (%d)" % control)

    b = make_bridge("w3b.sock")
    b._reader_thread = live_thread(b)
    b._socket_thread = dead_thread()
    fake.drain()
    run_writer(b, 0.4)
    got = len(pings(fake.drain()))
    check(got == 0, "dead socket thread stops the pings (%d)" % got)

# --- W4: reader thread dead -> pings stop -------------------------------------
print("W4: reader thread dead -> no pings")
with notify_env(NOTIFY_SOCKET=notify_path, WATCHDOG_USEC=int(INTERVAL_S * 2e6)):
    b = make_bridge("w4.sock")
    b._reader_thread = dead_thread()
    b._socket_thread = live_thread(b)
    fake.drain()
    run_writer(b, 0.4)
    got = len(pings(fake.drain()))
    check(got == 0, "dead reader thread stops the pings (%d)" % got)

# --- W5: writer loop stuck in a serial write -> pings stop --------------------
print("W5: writer loop stuck in a serial write -> pings stop")
with notify_env(NOTIFY_SOCKET=notify_path, WATCHDOG_USEC=int(INTERVAL_S * 2e6)):
    b = make_bridge("w5.sock", keepalive_ms=KEEPALIVE_MS)
    b._reader_thread = live_thread(b)
    b._socket_thread = live_thread(b)
    stuck = threading.Event()
    release = threading.Event()

    def blocking_send(obj):
        if stuck.is_set():
            release.wait(5.0)  # the serial write that never returns
        b.sent.append(obj)
        return True

    b._send_line = blocking_send
    b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})  # keep-alive has work
    fake.drain()
    wt = threading.Thread(target=b._writer_loop, daemon=True)
    wt.start()
    time.sleep(0.4)
    before = len(pings(fake.drain()))
    check(before >= 2, "writer loop pings while not stuck (%d)" % before)
    stuck.set()
    time.sleep(0.1)  # the writer blocks on its next keep-alive send
    fake.drain()
    time.sleep(0.5)
    after = len(pings(fake.drain()))
    check(after == 0, "stuck writer loop stops the pings (%d)" % after)
    release.set()
    b._stop.set()
    wt.join(timeout=2.0)
    check(not wt.is_alive(), "stuck writer loop exits after release and stop")

# --- W6: no-op without NOTIFY_SOCKET ------------------------------------------
print("W6: no NOTIFY_SOCKET -> no-op, writer loop unaffected")
with notify_env(WATCHDOG_USEC=int(INTERVAL_S * 2e6)):
    check(mod.sd_notify("READY=1") is False, "sd_notify returns False when unset")
    b = make_bridge("w6.sock")
    b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})
    b._reader_thread = live_thread(b)
    b._socket_thread = live_thread(b)
    check(run_writer(b, 0.3), "writer loop exits with no NOTIFY_SOCKET")
    check(sum(1 for d in b.sent if d.get("cmd") == "drive") >= 2,
          "keep-alive still runs with no NOTIFY_SOCKET")

# --- W7: abstract-namespace form ("@name") -------------------------------------
print("W7: NOTIFY_SOCKET=@name delivers to the abstract namespace")
abstract_name = "tankie-wd-%d-%d" % (os.getpid(), int(time.time() * 1000) % 100000)
abs_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
abs_sock.bind("\0" + abstract_name)
abs_sock.settimeout(2.0)
with notify_env(NOTIFY_SOCKET="@" + abstract_name):
    ok = mod.sd_notify("WATCHDOG=1")
    got = abs_sock.recv(4096).decode() if ok else None
check(ok is True and got == "WATCHDOG=1",
      "abstract-namespace datagram delivered (returned %r, got %r)" % (ok, got))
abs_sock.close()

# --- W8: never raises when the socket is gone --------------------------------
print("W8: sd_notify never raises; the writer loop keeps running")
not_a_socket = short_path("plain.txt")
with open(not_a_socket, "w") as f:
    f.write("x")
gone_cases = {
    "missing path": short_path("missing.sock"),
    "regular file": not_a_socket,
    "empty abstract name": "@",
    "directory": SANDBOX,
}
for label, target in gone_cases.items():
    with notify_env(NOTIFY_SOCKET=target):
        try:
            res = mod.sd_notify("WATCHDOG=1")
            check(res is False, "%s: sd_notify returns False (%r)" % (label, res))
        except Exception as e:  # the test is that this never happens
            check(False, "%s: sd_notify raised %r" % (label, e))

with notify_env(NOTIFY_SOCKET=short_path("missing.sock"), WATCHDOG_USEC=int(INTERVAL_S * 2e6)):
    b = make_bridge("w8.sock")
    b._dispatch({"cmd": "drive", "speed": 40, "steer": 0})
    b._reader_thread = live_thread(b)
    b._socket_thread = live_thread(b)
    try:
        ok = run_writer(b, 0.3)
    except Exception as e:
        ok = False
        print("   writer raised: %r" % e)
    check(ok, "writer loop runs to completion with the notify socket gone")
    check(sum(1 for d in b.sent if d.get("cmd") == "drive") >= 2,
          "keep-alive still sends with the notify socket gone")

# --- W9: the ping takes no bridge lock ----------------------------------------
print("W9: _watchdog_ping completes while every bridge lock is held")
with notify_env(NOTIFY_SOCKET=notify_path, WATCHDOG_USEC=60000000):
    b = make_bridge("w9.sock")
    b._reader_thread = live_thread(b)
    b._socket_thread = live_thread(b)
    fake.drain()
    locks = [b._active_drive_lock, b._mode_lock, b._ack_lock, b._serial_lock, b._write_lock]
    for lk in locks:
        lk.acquire()
    try:
        t = threading.Thread(target=b._watchdog_ping, daemon=True)
        t.start()
        t.join(timeout=2.0)
        finished = not t.is_alive()
    finally:
        for lk in reversed(locks):
            lk.release()
    check(finished, "_watchdog_ping returns while all bridge locks are held")
    check(pings(fake.drain()) == ["WATCHDOG=1"], "the ping was sent while locks were held")
    b._stop.set()

# --- W10: interval and WATCHDOG_PID rules --------------------------------------
print("W10: watchdog_interval_s() rules")
with notify_env():
    check(mod.watchdog_interval_s() == mod.DEFAULT_WATCHDOG_INTERVAL_S,
          "no WATCHDOG_USEC -> default interval")
for val, want in [("5000000", 2.5), ("10000000", 5.0), ("0", mod.DEFAULT_WATCHDOG_INTERVAL_S),
                  ("-3", mod.DEFAULT_WATCHDOG_INTERVAL_S), ("junk", mod.DEFAULT_WATCHDOG_INTERVAL_S)]:
    with notify_env(WATCHDOG_USEC=val):
        got = mod.watchdog_interval_s()
        check(got == want, "WATCHDOG_USEC=%r -> %r (got %r)" % (val, want, got))
with notify_env(WATCHDOG_USEC=5000000, WATCHDOG_PID=os.getpid() + 100000):
    check(mod.watchdog_interval_s() is None, "WATCHDOG_PID of another process -> no pings")
with notify_env(WATCHDOG_USEC=5000000, WATCHDOG_PID=os.getpid()):
    check(mod.watchdog_interval_s() == 2.5, "WATCHDOG_PID of this process -> pings")

# --- W11: real daemon runs (main() in a child process, stubbed serial) -------
print("W11: main() in a child process: SIGTERM shutdown, double SIGTERM, start failure")
import json as _json
import subprocess

RUNNER = """
import json, runpy, sys, time, types
WIRE, CFG = %(wire)r, %(cfg)r
ser = types.ModuleType("serial")
class FakeSerial:
    def __init__(self, *a, **k):
        pass
    def reset_input_buffer(self):
        pass
    def read(self, n):
        time.sleep(0.05)
        return b""
    def write(self, data):
        if data.startswith(b'{"cmd":"stop"}'):
            time.sleep(0.5)  # keep stop() busy: a second SIGTERM lands inside it
        with open(WIRE, "ab") as f:
            f.write(data)
    def flush(self):
        pass
    def close(self):
        pass
ser.Serial = FakeSerial
sys.modules["serial"] = ser
yml = types.ModuleType("yaml")
yml.safe_load = lambda f: json.load(open(CFG))
sys.modules["yaml"] = yml
sys.argv = ["bridge.py", "--config", %(cfgyaml)r]
runpy.run_path(%(bridge)r, run_name="__main__")
"""


def run_daemon(name, port_exists=True, second_sigterm=False):
    """Run the real daemon once and return what it did. Always cleans up:
    the child is killed if still alive, the notify socket is closed and the
    case directory is removed, even when a check or an exception fails."""
    case_dir = tempfile.mkdtemp(prefix="we", dir=SANDBOX)
    res = {"rc": None, "got": [], "wire": "", "sock_exists": None, "state": None}
    proc = None
    notify_path = short_path("e%s.sock" % name)  # short: AF_UNIX limit
    fake_n = None
    try:
        port = os.path.join(case_dir, "ttyfake")
        if port_exists:
            open(port, "w").close()
        cfg_yaml = os.path.join(case_dir, "bridge.yaml")
        open(cfg_yaml, "w").close()
        wire_log = os.path.join(case_dir, "wire.log")
        sock_path = os.path.join(case_dir, "b.sock")
        state_path = os.path.join(case_dir, "state.json")
        cfg_json = os.path.join(case_dir, "cfg.json")
        with open(cfg_json, "w") as f:
            _json.dump({"serial_port": port, "state_file": state_path,
                        "socket_path": sock_path, "keepalive_ms": 50}, f)
        runner_path = os.path.join(case_dir, "runner.py")
        with open(runner_path, "w") as f:
            f.write(RUNNER % {"wire": wire_log, "cfg": cfg_json,
                              "cfgyaml": cfg_yaml, "bridge": os.path.abspath(path)})

        fake_n = FakeNotify(notify_path)
        env = dict(os.environ, NOTIFY_SOCKET=notify_path, WATCHDOG_USEC="5000000")
        env.pop("WATCHDOG_PID", None)
        proc = subprocess.Popen([sys.executable, runner_path], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        got = res["got"]
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and proc.poll() is None \
                and not ("READY=1" in got and "WATCHDOG=1" in got):
            fake_n.sock.setblocking(True)
            fake_n.sock.settimeout(0.5)
            try:
                got.append(fake_n.sock.recv(4096).decode())
            except socket.timeout:
                pass
            finally:
                fake_n.sock.setblocking(False)
        if "WATCHDOG=1" in got and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            if second_sigterm:
                # STOPPING=1 is the first thing stop() sends; the stop-line
                # write then sleeps, so this signal arrives during stop().
                t_end = time.monotonic() + 5.0
                while time.monotonic() < t_end and "STOPPING=1" not in got:
                    fake_n.sock.setblocking(True)
                    fake_n.sock.settimeout(0.5)
                    try:
                        got.append(fake_n.sock.recv(4096).decode())
                    except socket.timeout:
                        pass
                    finally:
                        fake_n.sock.setblocking(False)
                proc.send_signal(signal.SIGTERM)
        try:
            res["rc"] = proc.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            res["rc"] = "timeout"
        time.sleep(0.1)
        got += fake_n.drain()
        res["sock_exists"] = os.path.exists(sock_path)
        if os.path.exists(wire_log):
            res["wire"] = open(wire_log, "rb").read().decode()
        if os.path.exists(state_path):
            with open(state_path) as f:
                res["state"] = _json.load(f)
        return res
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if fake_n is not None:
            fake_n.close()
        shutil.rmtree(case_dir, ignore_errors=True)


if os.name != "posix":
    print("SKIP: daemon SIGTERM tests need POSIX")
else:
    r = run_daemon("sig")
    check(r["got"][:1] == ["READY=1"] and "WATCHDOG=1" in r["got"],
          "daemon sends READY=1 first, then WATCHDOG=1 while running: %r" % r["got"])
    check(r["rc"] == 0, "daemon exits 0 on SIGTERM (rc=%r)" % (r["rc"],))
    check("STOPPING=1" in r["got"], "daemon sends STOPPING=1 on SIGTERM: %r" % r["got"])
    check('{"cmd":"stop"}' in r["wire"], "SIGTERM runs stop(): a stop line reaches the ESP")
    check(r["sock_exists"] is False, "SIGTERM runs stop(): the socket file is removed")

    r = run_daemon("dbl", second_sigterm=True)
    check(r["rc"] == 0, "a second SIGTERM right after the first does not abort shutdown (rc=%r)" % (r["rc"],))
    check("STOPPING=1" in r["got"], "second SIGTERM: STOPPING=1 still sent: %r" % r["got"])
    check('{"cmd":"stop"}' in r["wire"], "second SIGTERM: stop line still reaches the ESP")
    check(r["sock_exists"] is False, "second SIGTERM: socket file still removed")

    r = run_daemon("nop", port_exists=False)
    check(r["rc"] == 1, "missing serial port: daemon exits 1 (rc=%r)" % (r["rc"],))
    check("READY=1" not in r["got"], "missing serial port: no READY=1 is sent: %r" % r["got"])
    check(r["wire"] == "", "missing serial port: nothing is written to the ESP")
    check(r["state"] is not None and r["state"].get("link_up") is False,
          "missing serial port: finally -> stop() records link_up false: %r" % (r["state"],))

fake.close()
shutil.rmtree(SANDBOX, ignore_errors=True)

print()
if failures:
    print("FAILED: %d check(s)" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all bridge watchdog checks passed")
