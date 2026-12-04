#!/usr/bin/env python3
"""
Tankie serial CLI — issue #29.

Drives the tank through the bridge daemon (Unix socket) or directly over
the serial port in raw mode.

Usage:
  tankie-serial drive --speed 50 --steer 0
  tankie-serial pan 90
  tankie-serial tilt 30
  tankie-serial pan-rel 20                 # relative from current pan (issue #31)
  tankie-serial tilt-rel -10               # relative from current tilt (issue #31)
  tankie-serial center                     # pan=90 + tilt=90 (issue #31)
  tankie-serial sweep --axis pan --from 0 --to 180 [--steps 20]  (issue #31)
  tankie-serial stop
  tankie-serial state
  tankie-serial watchdog-test              # drop keep-alive; ESP watchdog fires only if moving (start a slow drive first)
  tankie-serial wifi --ssid tankie-lan [--ip 192.168.178.126 --gateway 192.168.178.1]   (issue #56)
                                         # the password is prompted (no echo), or read from
                                         # stdin with --pass-stdin (empty line = open network).
                                         # It is never a command-line argument (issue #199).
  tankie-serial wifi --reset          # clear the stored WiFi config; the OTA login is kept (issue #56, #201)
  tankie-serial wifi                  # print the ESP's ssid/mode/ip (issue #56, #199);
                                         # ok:false if the ESP does not reply in time
                                         # wifi is acked by the ESP (issue #178): the reply is
                                         # ok:false when the ESP rejects the config. ssid/pass
                                         # may be UTF-8 (sent as raw bytes); control characters
                                         # and a line over 255 bytes are refused.
  tankie-serial reboot                # reboot the ESP on demand (issue #56)
  tankie-serial ota-auth --user Tankie   # set the ESP OTA login (issue #201); the
                                         # password is prompted (no echo) or read from
                                         # stdin, never taken from the command line
  tankie-serial raw --port /dev/ttyS0          # direct, no daemon

  --raw    Talk directly to the serial port (bypass the daemon).
  --config path to config.yaml (default: next to this script)

Motion through the daemon needs maintenance mode on, and the matching mode set
to human (issue #193): the drive mode for drive/stop, the camera mode for
pan/tilt/center/sweep. `stop` also works while drive mode is ai (maintenance
on): it is the kill switch and switches drive mode back to human. Turn maintenance on in the Pi UI (Control tab), or set
maintenance_start: true and control_start (drive/camera: human) in
/etc/tankie/serial_bridge.yaml, then restart the bridge. Without that the daemon replies code "mode".
"""

import argparse
import getpass
import json
import os
import socket
import sys

try:
    import yaml
except ImportError:
    yaml = None

DEFAULTS = {
    "serial_port": "/dev/ttyS0",
    "baud": 921600,
    "socket_path": "/run/tankie/bridge.sock",
    "state_file": "/var/lib/tankie/state.json",
}


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path) and yaml:
        with open(path) as f:
            cfg.update(yaml.safe_load(f) or {})
    return cfg


def check_printable_ascii(name, value):
    """Exit with an error unless value is printable ASCII (0x20..0x7e). The ESP
    stores the bytes as sent, so anything else would be stored mangled (issue
    #201). The value is never echoed."""
    if not all(0x20 <= ord(ch) <= 0x7E for ch in value):
        sys.exit(f"{name} must be printable ASCII only (0x20-0x7e)")


def check_wifi_text(name, value):
    """Exit with an error if a set_wifi string has a control character (0x00-0x1f,
    0x7f). The firmware cannot decode an escape for one, so it would be stored
    wrong (issue #178). Non-ASCII UTF-8 is allowed. The value is never echoed."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        sys.exit(f"{name} must not contain control characters")


class _RefusePassFlag(argparse.Action):
    """`wifi --pass VALUE` is refused: the value would be visible in `ps`."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error("--pass is not accepted (the password would show in `ps`): "
                     "run wifi in a terminal to be prompted, or pipe it with --pass-stdin")


def read_wifi_password(from_stdin):
    """The Wi-Fi password: one line from stdin (--pass-stdin), or a no-echo
    prompt in a terminal. Never a command-line argument, never printed."""
    if from_stdin:
        line = sys.stdin.readline()
        if line == "":
            # EOF (failed producer, </dev/null): don't silently configure an
            # open network. An intentionally empty line ("\n") still means open.
            sys.exit("no password on stdin (send an empty line for an open network)")
        return line.rstrip("\r\n")
    return getpass.getpass("Wi-Fi password (empty for an open network): ")


def read_ota_password():
    """Read the OTA password from the terminal (no echo) or from one line of
    stdin. It is never a command-line argument, so `ps` cannot show it. It is
    never printed."""
    if sys.stdin.isatty():
        password = getpass.getpass("OTA password: ")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    if not password:
        sys.exit("no OTA password given (prompt or stdin)")
    return password


def send_via_socket(cfg, cmd):
    """Send a command to the bridge daemon over the Unix socket."""
    sock_path = cfg["socket_path"]
    if not os.path.exists(sock_path):
        sys.exit(f"bridge socket not found at {sock_path} — is tankie-serial running?")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(3.0)
    s.connect(sock_path)
    # Issue #192: tag the command as a human (CLI) source. --raw does not use
    # this path, so it is not tagged.
    s.sendall((json.dumps(dict(cmd, src="cli")) + "\n").encode())
    data = b""
    while b"\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
    return json.loads(data.decode().strip()) if data else {}


def send_raw(cfg, cmd):
    """Send a command directly over the serial port (bypass the daemon)."""
    try:
        import serial
    except ImportError:
        sys.exit("pyserial required for --raw: pip3 install pyserial")
    port = cfg["serial_port"]
    if not os.path.exists(port):
        sys.exit(f"serial port {port} not found")
    # Issue #178: non-ASCII stays raw UTF-8 (the firmware copies the bytes), so
    # an SSID with an umlaut is not stored as \uXXXX escapes.
    data = json.dumps(cmd, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(data) > 255:   # the firmware's line limit (issue #158); the daemon adds an id
        sys.exit("command line is over 255 bytes (ssid/pass too long)")
    s = serial.Serial(port, cfg["baud"], timeout=1.0)
    s.reset_input_buffer()
    s.write(data + b"\n")
    s.flush()
    # Read the response (ack / error / state) for ~1 s.
    resp = b""
    import time
    end = time.time() + 1.0
    while time.time() < end:
        d = s.read(256)
        if d:
            resp += d
            if b"\n" in resp:
                break
    s.close()
    out = []
    for ln in resp.decode("utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    return out


def main():
    ap = argparse.ArgumentParser(
        description="Tankie serial CLI",
        epilog=("Motion through the bridge needs maintenance mode on and the matching "
                "mode set to human (drive mode for drive/stop, camera mode for "
                "pan/tilt/center/sweep). A stop with maintenance on also works in "
                "ai drive mode (kill switch: it switches drive mode to human). Turn maintenance on in the Pi UI (Control tab), or set "
                "maintenance_start: true and control_start in "
                "/etc/tankie/serial_bridge.yaml, then restart the bridge."))
    ap.add_argument("--raw", action="store_true", help="talk directly to the port")
    ap.add_argument("--config", default=None, help="path to config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("drive", help="drive the tank")
    d.add_argument("--speed", type=int, default=0, help="-255..255")
    d.add_argument("--steer", type=int, default=0, help="-255..255")

    p = sub.add_parser("pan", help="set pan angle (0-180)")
    p.add_argument("angle", type=int)

    t = sub.add_parser("tilt", help="set tilt angle (0-180)")
    t.add_argument("angle", type=int)

    pr = sub.add_parser("pan-rel", help="pan by a delta from the current angle (issue #31)")
    pr.add_argument("delta", type=int, help="-180..180")

    tr = sub.add_parser("tilt-rel", help="tilt by a delta from the current angle (issue #31)")
    tr.add_argument("delta", type=int, help="-180..180")

    sub.add_parser("center", help="center the camera: pan=90 + tilt=90 (issue #31)")

    sw = sub.add_parser("sweep", help="sweep the camera across a range (issue #31)")
    sw.add_argument("--axis", choices=["pan", "tilt"], default="pan")
    sw.add_argument("--from", dest="frm", type=int, default=0, help="start angle (0-180)")
    sw.add_argument("--to", type=int, default=180, help="end angle (0-180)")
    sw.add_argument("--steps", type=int, default=20, help="1..50")

    sub.add_parser("stop", help="stop the motors")
    sub.add_parser("state", help="show the bridge state")
    sub.add_parser("watchdog-test", help="drop keep-alive (no stop sent); ESP watchdog fires only if the last drive was non-zero")

    wf = sub.add_parser("wifi", help="configure/query WiFi over the serial link (issue #56)")
    wf.add_argument("--ssid", default=None, help="WiFi SSID (required unless --reset)")
    wf.add_argument("--pass-stdin", action="store_true",
                    help="read the WiFi password as one line from stdin (no echo prompt)")
    wf.add_argument("--pass", dest="legacy_pass", nargs="?", default=None,
                    action=_RefusePassFlag, help=argparse.SUPPRESS)
    wf.add_argument("--ip", default=None, help="static IP (empty/dhcp = DHCP)")
    wf.add_argument("--gateway", default=None, help="gateway (optional; derived x.x.x.1 if omitted)")
    wf.add_argument("--reset", action="store_true", help="wipe the stored WiFi config")

    sub.add_parser("reboot", help="reboot the ESP on demand (issue #56)")

    oa = sub.add_parser("ota-auth", help="set the ESP OTA login (issue #201)")
    oa.add_argument("--user", required=True, help="OTA user: 1-32 printable ASCII, no ':'")

    args = ap.parse_args()

    # Resolve config
    cfg_path = args.config
    if cfg_path is None:
        here = os.path.dirname(os.path.abspath(__file__))
        candidate = os.path.join(here, "..", "conf", "serial_bridge.yaml")
        if not os.path.exists(candidate):
            candidate = "/etc/tankie/serial_bridge.yaml"
        if os.path.exists(candidate):
            cfg_path = candidate
    cfg = load_config(cfg_path)

    if args.cmd == "drive":
        cmd = {"cmd": "drive", "speed": args.speed, "steer": args.steer}
    elif args.cmd == "pan":
        cmd = {"cmd": "pan", "angle": args.angle}
    elif args.cmd == "tilt":
        cmd = {"cmd": "tilt", "angle": args.angle}
    elif args.cmd == "pan-rel":
        cmd = {"cmd": "pan-rel", "delta": args.delta}
    elif args.cmd == "tilt-rel":
        cmd = {"cmd": "tilt-rel", "delta": args.delta}
    elif args.cmd == "center":
        cmd = {"cmd": "center"}
    elif args.cmd == "sweep":
        cmd = {"cmd": "sweep", "axis": args.axis, "from": args.frm,
               "to": args.to, "steps": args.steps}
    elif args.cmd == "stop":
        cmd = {"cmd": "stop"}
    elif args.cmd == "state":
        cmd = {"cmd": "state"}
    elif args.cmd == "watchdog-test":
        cmd = {"cmd": "watchdog-test"}
    elif args.cmd == "wifi":
        if args.reset:
            cmd = {"cmd": "set_wifi", "reset": True}
        elif args.ssid:
            if not args.pass_stdin and not sys.stdin.isatty():
                ap.error("wifi needs the password: run it in a terminal (prompt) "
                         "or give it on stdin with --pass-stdin")
            cmd = {"cmd": "set_wifi", "ssid": args.ssid,
                   "pass": read_wifi_password(args.pass_stdin)}
            if args.ip is not None:
                cmd["ip"] = args.ip
            if args.gateway is not None:
                cmd["gateway"] = args.gateway
            for name in ("ssid", "pass", "ip", "gateway"):
                if name in cmd:
                    check_wifi_text("--" + name, cmd[name])   # the flag names match
        else:
            cmd = {"cmd": "get_wifi"}
    elif args.cmd == "reboot":
        cmd = {"cmd": "reboot"}
    elif args.cmd == "ota-auth":
        # The password is read here and sent once; it is not printed.
        check_printable_ascii("--user", args.user)
        password = read_ota_password()
        check_printable_ascii("OTA password", password)
        cmd = {"cmd": "set_ota_auth", "user": args.user, "password": password}
    else:
        ap.error(f"unknown command {args.cmd}")

    if args.raw:
        result = send_raw(cfg, cmd)
    else:
        result = send_via_socket(cfg, cmd)

    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
