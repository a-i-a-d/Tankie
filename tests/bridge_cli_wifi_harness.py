#!/usr/bin/env python3
# Host test for raspberry_pi/serial_bridge/tankie-serial.py: the wifi command
# must never put the Wi-Fi password in argv (issue #199, part 2).
#
#   - `wifi --pass VALUE` is refused with a hint (the value would show in ps).
#   - `wifi --ssid X --pass-stdin` sends the password read from stdin, and it
#     is not in the argv of the process.
#   - `wifi --ssid X` without a terminal and without --pass-stdin is refused
#     (no silent open network).
#   - `wifi` alone sends get_wifi, and the reply is printed.
#
# Usage: python3 tests/bridge_cli_wifi_harness.py
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout

failures = []


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
script = os.path.join(root, "raspberry_pi", "serial_bridge", "tankie-serial.py")
SECRET = "Hunter2-Geheim!"

tmp = tempfile.mkdtemp(prefix="tankie_cli_wifi_")
cfg_path = os.path.join(tmp, "serial_bridge.yaml")
with open(cfg_path, "w", encoding="utf-8") as fh:
    fh.write("socket_path: %s\n" % os.path.join(tmp, "missing.sock"))


def run(args, stdin_text=""):
    return subprocess.run([sys.executable, script, "--config", cfg_path] + args,
                          input=stdin_text, capture_output=True, text=True, timeout=30)


print("W1: --pass VALUE is refused with a hint")
res = run(["wifi", "--ssid", "tankie-lan", "--pass", SECRET])
check(res.returncode != 0, "exit code is non-zero: %r" % res.returncode)
check("--pass-stdin" in res.stderr and "ps" in res.stderr, "hint names --pass-stdin: " + res.stderr.strip())
check(SECRET not in res.stderr and SECRET not in res.stdout, "password not echoed")

print("W2: no terminal and no --pass-stdin -> refused (no open network by accident)")
res = run(["wifi", "--ssid", "tankie-lan"])
check(res.returncode != 0 and "--pass-stdin" in res.stderr, "refused: " + res.stderr.strip())

# In-process checks: the real main() with the socket call replaced.
spec = importlib.util.spec_from_file_location("tankie_serial", script)
ts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ts)

captured = []


def fake_send(cfg, cmd):
    captured.append(dict(cmd))
    return {"ok": True}


ts.send_via_socket = fake_send
real_argv = sys.argv
real_stdin = sys.stdin

print("W3: --pass-stdin reads the password from stdin; argv holds no secret")
argv = ["tankie-serial", "--config", cfg_path, "wifi", "--ssid", "tankie-lan", "--pass-stdin"]
sys.argv = argv
sys.stdin = io.StringIO(SECRET + "\n")
try:
    with redirect_stdout(io.StringIO()):
        ts.main()
finally:
    sys.argv = real_argv
    sys.stdin = real_stdin
check(captured and captured[-1] == {"cmd": "set_wifi", "ssid": "tankie-lan", "pass": SECRET},
      "set_wifi sent with the stdin password: " + repr(captured[-1:]))
check(not any(SECRET in a for a in argv), "password is not in argv")

print("W4: an empty stdin line means an open network (empty password)")
captured.clear()
sys.argv = ["tankie-serial", "--config", cfg_path, "wifi", "--ssid", "cafe", "--pass-stdin"]
sys.stdin = io.StringIO("\n")
try:
    with redirect_stdout(io.StringIO()):
        ts.main()
finally:
    sys.argv = real_argv
    sys.stdin = real_stdin
check(captured and captured[-1] == {"cmd": "set_wifi", "ssid": "cafe", "pass": ""},
      "empty password sent: " + repr(captured[-1:]))

print("W5: wifi with no arguments queries get_wifi and prints the reply")
captured.clear()
ts.send_via_socket = lambda cfg, cmd: (captured.append(dict(cmd)),
                                        {"ok": True, "ssid": "tankie-lan", "mode": "sta",
                                         "ip": "192.168.178.126"})[1]
sys.argv = ["tankie-serial", "--config", cfg_path, "wifi"]
out = io.StringIO()
try:
    with redirect_stdout(out):
        ts.main()
finally:
    sys.argv = real_argv
check(captured == [{"cmd": "get_wifi"}], "get_wifi sent: " + repr(captured))
check(json.loads(out.getvalue()).get("ip") == "192.168.178.126", "reply printed: " + out.getvalue().strip())

print()
if failures:
    print("FAILED: %d check(s) failed" % len(failures))
    sys.exit(1)
print("OK: all tankie-serial wifi checks passed")
