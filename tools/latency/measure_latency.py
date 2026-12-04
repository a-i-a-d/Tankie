#!/usr/bin/env python3
"""Software latency of the human control path (issue #202).

Measures three legs of the path and prints min / median / p95 / max in ms:

  ui_ping      browser-facing WebSocket round trip: connect to ``/ws/ping``
               with Basic auth, wait for ``pong``. Includes the WebSocket
               handshake, because that is what a new page load pays.
  ui_control   round trip of one ``/ws/control`` message on one open socket:
               ``{"type":"drive","speed":0,"steer":0}``. The UI answers it
               at once with ``not_driver`` (a connection that is not the
               driver never reaches the bridge), so nothing moves.
  bridge_state one ``{"cmd":"state","src":"cli"}`` over the bridge Unix
               socket: socket plus bridge overhead. ``state`` is always
               allowed and never touches the ESP.
  bridge_esp_ack  (opt-in, ``--esp``) a zero drive, ``{"cmd":"drive","speed":0,
               "steer":0,"src":"cli"}``, which the ESP acks. It is the least
               invasive command the ESP acks: it never moves the tank, but it
               does write to the ESP and cancels an active drive. It runs only
               while drive is ``human`` and maintenance is on (src cli needs
               maintenance). Otherwise it is skipped, and nothing is written.

It never sends a motion command, a mode change, a ``stop`` (a stop in ai mode
is the kill switch), or a camera command.

The password is read from ``TANKIE_UI_PASSWORD``, or prompted for on a TTY. It
is never a command-line argument, so it does not show up in ``ps``.

Needs the ``websockets`` package for ``ui_*`` (the UI venv has it). Everything
else is stdlib. Exit status: 0 when every measurement is ok or skipped, 1 if
any failed, 2 for bad usage.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as _dt
import getpass
import json
import math
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

__all__ = ["summarize", "run_measurements", "render_table", "main"]

SCHEMA_VERSION = 1
DEFAULT_URL = "http://localhost:8090"
DEFAULT_USER = "Tankie"
DEFAULT_SOCKET = "/run/tankie/bridge.sock"
DEFAULT_COUNT = 50
DEFAULT_TIMEOUT_S = 2.0
DEFAULT_SERVICES = ("tankie-brain", "mediamtx")
PASSWORD_ENV = "TANKIE_UI_PASSWORD"
SCENARIO_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_REPLY_BYTES = 64 * 1024  # same cap as the UI's bridge client
MEASUREMENT_ORDER = ("ui_ping", "ui_control", "bridge_state", "bridge_esp_ack")


class Failure(Exception):
    """A measurement could not be completed. ``str(exc)`` is shown as the error."""


class Skipped(Exception):
    """A measurement was not run on purpose. ``str(exc)`` is the reason."""


# -- statistics ---------------------------------------------------------------

def summarize(samples: List[float]) -> Dict[str, float]:
    """min / median / p95 / max / mean of ``samples`` (ms), rounded to 0.001.

    median is the usual median (mean of the two middle values for even n).
    p95 is nearest-rank: the smallest sample with at least 95 % of the samples
    at or below it, so for n <= 20 it is the max. Raises ``ValueError`` on an
    empty list.
    """
    if not samples:
        raise ValueError("no samples")
    ordered = sorted(samples)
    n = len(ordered)
    rank = max(1, math.ceil(0.95 * n))
    return {
        "min": round(ordered[0], 3),
        "median": round(statistics.median(ordered), 3),
        "p95": round(ordered[rank - 1], 3),
        "max": round(ordered[-1], 3),
        "mean": round(statistics.fmean(ordered), 3),
    }


# -- bridge (Unix socket) -------------------------------------------------------

def bridge_request(socket_path: str, cmd: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
    """One JSON line out, one JSON line back, close. Raises Failure or OSError."""
    line = (json.dumps(cmd, separators=(",", ":")) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_s)
        sock.connect(socket_path)
        sock.sendall(line)
        buf = bytearray()
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_REPLY_BYTES:
                raise Failure("bridge reply too large")
    first = bytes(buf).split(b"\n", 1)[0]
    if not first:
        raise Failure("bridge closed without a reply")
    try:
        reply = json.loads(first.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise Failure("bridge reply is not JSON") from exc
    if not isinstance(reply, dict):
        raise Failure("bridge reply is not a JSON object")
    return reply


def _measure_bridge_state(samples: List[float], socket_path: str, count: int, timeout_s: float) -> None:
    for _ in range(count):
        t0 = time.perf_counter()
        reply = bridge_request(socket_path, {"cmd": "state", "src": "cli"}, timeout_s)
        dt = (time.perf_counter() - t0) * 1000.0
        if reply.get("ok") is False:
            raise Failure(f"bridge refused state: {reply.get('error', 'no reason given')}")
        samples.append(dt)


def _esp_preflight(socket_path: str, timeout_s: float) -> None:
    """Raise Skipped unless drive is human and maintenance is on (src cli needs it)."""
    state = bridge_request(socket_path, {"cmd": "state", "src": "cli"}, timeout_s)
    control = state.get("control") or {}
    if control.get("drive") != "human":
        raise Skipped("drive is in ai mode; the zero drive would be rejected (set drive to human)")
    if state.get("maintenance") is not True:
        raise Skipped("maintenance mode is off; src cli needs it (turn it on in the Control tab)")


def _measure_esp_ack(samples: List[float], socket_path: str, count: int,
                     timeout_s: float, enabled: bool) -> None:
    if not enabled:
        raise Skipped("not requested: pass --esp (writes a zero drive to the ESP)")
    _esp_preflight(socket_path, timeout_s)
    for _ in range(count):
        t0 = time.perf_counter()
        # A zero drive from cli in human mode with maintenance on. It is acked by
        # the ESP (ok:true) and cannot move the tank.
        reply = bridge_request(socket_path, {"cmd": "drive", "speed": 0, "steer": 0, "src": "cli"},
                               timeout_s)
        dt = (time.perf_counter() - t0) * 1000.0
        if reply.get("ok") is not True:
            raise Failure(f"no ESP ack: {reply.get('error', 'no reason given')}")
        samples.append(dt)


# -- UI (WebSocket) -------------------------------------------------------------

def ws_url(base: str, path: str) -> str:
    """http(s)://host:port -> ws(s)://host:port<path>. Raises ValueError otherwise."""
    parts = urlsplit(base)
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(parts.scheme)
    if scheme is None or not parts.netloc:
        raise ValueError(f"url must be http:// or https:// with a host, got {base!r}")
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def basic_auth_header(user: str, password: str) -> Dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _ws_connect(uri: str, headers: Dict[str, str], timeout_s: float):
    try:
        from websockets.asyncio.client import connect
    except ImportError as exc:
        raise Failure("the websockets package is missing: pip install websockets "
                      "(or run this script with the UI venv's python)") from exc
    return connect(uri, additional_headers=headers, open_timeout=timeout_s,
                   close_timeout=timeout_s)


async def _next_reply(ws, timeout_s: float) -> Dict[str, Any]:
    """The next message that is not a periodic ``state`` push."""
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout_s)
        if not isinstance(raw, str):
            raise Failure("expected a text frame")
        try:
            msg = json.loads(raw)
        except ValueError as exc:
            raise Failure("UI reply is not JSON") from exc
        if isinstance(msg, dict) and msg.get("type") != "state":
            return msg


async def _ping_once(uri: str, headers: Dict[str, str], timeout_s: float) -> float:
    t0 = time.perf_counter()
    async with _ws_connect(uri, headers, timeout_s) as ws:
        reply = await asyncio.wait_for(ws.recv(), timeout_s)
    dt = (time.perf_counter() - t0) * 1000.0
    if reply != "pong":
        raise Failure("unexpected reply to /ws/ping")
    return dt


async def _measure_ui_ping(samples: List[float], base: str, headers: Dict[str, str],
                           count: int, timeout_s: float) -> None:
    uri = ws_url(base, "/ws/ping")
    await _ping_once(uri, headers, timeout_s)  # warm-up: first auth check, not counted
    for _ in range(count):
        samples.append(await _ping_once(uri, headers, timeout_s))


async def _measure_ui_control(samples: List[float], base: str, headers: Dict[str, str],
                              count: int, timeout_s: float) -> None:
    uri = ws_url(base, "/ws/control")
    # No Origin header: non-browser clients are allowed (same-origin rule in app.py).
    async with _ws_connect(uri, headers, timeout_s) as ws:
        for _ in range(count):
            t0 = time.perf_counter()
            await ws.send(json.dumps({"type": "drive", "speed": 0, "steer": 0}))
            reply = await _next_reply(ws, timeout_s)
            dt = (time.perf_counter() - t0) * 1000.0
            # A watcher's zero drive is refused by the UI itself; the bridge is not called.
            if reply.get("type") != "error" or reply.get("code") != "not_driver":
                raise Failure(f"unexpected reply to a zero drive: {reply.get('type')}/{reply.get('code')}")
            samples.append(dt)


def _run_async(fn: Callable[..., Any], *args: Any) -> Callable[[List[float]], None]:
    def runner(samples: List[float]) -> None:
        asyncio.run(fn(samples, *args))
    return runner


# -- host info --------------------------------------------------------------------

def _service_state(name: str) -> str:
    exe = shutil.which("systemctl")
    if exe is None:
        return "unknown"
    try:
        out = subprocess.run([exe, "is-active", name], capture_output=True, text=True,
                             timeout=5, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out or "unknown"


def host_info(services: List[str]) -> Dict[str, Any]:
    try:
        load: Optional[List[float]] = [round(x, 2) for x in os.getloadavg()]
    except (OSError, AttributeError):
        load = None  # no getloadavg on this platform
    return {
        "hostname": socket.gethostname(),
        "cpu_count": os.cpu_count(),
        "loadavg": load,
        "services": {name: _service_state(name) for name in services},
    }


# -- run ----------------------------------------------------------------------------

def _describe(exc: BaseException) -> str:
    if isinstance(exc, Failure):
        return str(exc)
    text = str(exc)
    if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
        # The UI answers a bad login to a WebSocket with 403 (auth.py), HTTP with 401.
        text = f"HTTP {exc.response.status_code}: wrong username or password (or the UI refused it)"
    return (f"{type(exc).__name__}: {text}" if text else type(exc).__name__)[:200]


def _measure(label: str, fn: Callable[[List[float]], None]) -> Dict[str, Any]:
    samples: List[float] = []
    result: Dict[str, Any] = {"label": label, "status": "ok", "error": None, "reason": None}
    try:
        fn(samples)
    except Skipped as exc:
        result.update(status="skipped", reason=str(exc))
    except Exception as exc:  # noqa: BLE001 - report it and run the next measurement
        result.update(status="error", error=_describe(exc))
    result["n"] = len(samples)
    if samples:
        result.update(summarize(samples))
    else:
        result.update(min=None, median=None, p95=None, max=None, mean=None)
    return result


def run_measurements(*, scenario: str, url: str, user: str, password: str, socket_path: str,
                     count: int, timeout_s: float, esp: bool, services: List[str]) -> Dict[str, Any]:
    headers = basic_auth_header(user, password)
    measurements = {
        "ui_ping": _measure(
            "UI round trip, /ws/ping (incl. connect)",
            _run_async(_measure_ui_ping, url, headers, count, timeout_s)),
        "ui_control": _measure(
            "UI round trip, /ws/control zero drive (refused, no bridge)",
            _run_async(_measure_ui_control, url, headers, count, timeout_s)),
        "bridge_state": _measure(
            "bridge round trip, state (cli)",
            lambda s: _measure_bridge_state(s, socket_path, count, timeout_s)),
        "bridge_esp_ack": _measure(
            "bridge -> ESP ack, zero drive (cli, opt-in --esp)",
            lambda s: _measure_esp_ack(s, socket_path, count, timeout_s, esp)),
    }
    return {
        "schema": SCHEMA_VERSION,
        "scenario": scenario,
        "timestamp": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "host": host_info(services),
        "params": {"url": url, "user": user, "socket": socket_path, "count": count,
                   "timeout_s": timeout_s, "esp": esp},
        "measurements": {key: measurements[key] for key in MEASUREMENT_ORDER},
    }


def render_table(record: Dict[str, Any]) -> str:
    host = record["host"]
    load = host["loadavg"]
    load_txt = " ".join(str(x) for x in load) if load else "n/a"
    services = ", ".join(f"{k}: {v}" for k, v in host["services"].items()) or "none checked"
    lines = [
        f"Scenario: {record['scenario']}    {record['timestamp']}",
        f"Host: {host['hostname']}  cpus: {host['cpu_count']}  load: {load_txt}",
        f"Services: {services}",
        "",
        f"{'measurement':<58} {'n':>4} {'min':>8} {'median':>8} {'p95':>8} {'max':>8}  status",
    ]
    for key in MEASUREMENT_ORDER:
        m = record["measurements"][key]
        cells = [f"{m[c]:8.2f}" if m[c] is not None else f"{'-':>8}" for c in ("min", "median", "p95", "max")]
        status = m["status"]
        note = m["error"] or m["reason"]
        if note:
            status = f"{status}: {note}"
        lines.append(f"{m['label']:<58} {m['n']:>4} {' '.join(cells)}  {status}")
    lines.append("")
    lines.append("All times in ms. See tools/latency/README.md for what the numbers mean.")
    return "\n".join(lines)


# -- CLI ----------------------------------------------------------------------------

def _positive_int(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 1000:
        raise argparse.ArgumentTypeError("must be 1-1000")
    return value


def _timeout(text: str) -> float:
    value = float(text)
    if not 0.1 <= value <= 30:
        raise argparse.ArgumentTypeError("must be 0.1-30 seconds")
    return value


def _scenario(text: str) -> str:
    if not SCENARIO_RE.match(text):
        raise argparse.ArgumentTypeError("use 1-64 letters, digits, '.', '_' or '-'")
    return text


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Measure the software latency of the human control path (issue #202).")
    p.add_argument("--url", default=DEFAULT_URL, help="UI base URL (default %(default)s)")
    p.add_argument("--user", default=DEFAULT_USER, help="UI username (default %(default)s)")
    p.add_argument("--socket", default=DEFAULT_SOCKET, help="bridge Unix socket (default %(default)s)")
    p.add_argument("-n", "--count", type=_positive_int, default=DEFAULT_COUNT,
                   help="samples per measurement (1-1000, default %(default)s)")
    p.add_argument("--scenario", type=_scenario, default="adhoc",
                   help="label for this run, e.g. idle or brain-running (default %(default)s)")
    p.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT_S,
                   help="seconds to wait for each reply (default %(default)s)")
    p.add_argument("--esp", action="store_true",
                   help="also measure bridge -> ESP ack with a zero drive. Writes to the ESP; "
                        "needs drive=human and maintenance on, else it is skipped")
    p.add_argument("--services", default=",".join(DEFAULT_SERVICES),
                   help="systemd units to report with systemctl is-active, comma-separated; "
                        "empty to skip (default %(default)s)")
    p.add_argument("--json", action="store_true", help="print the run as one JSON object instead of a table")
    p.add_argument("--out", metavar="FILE", help="append the run as one JSON line to FILE")
    return p


def _password() -> Optional[str]:
    env = os.environ.get(PASSWORD_ENV)
    if env:
        return env
    if sys.stdin.isatty():
        return getpass.getpass("UI password: ") or None
    return None


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    password = _password()
    if password is None:
        print(f"error: set {PASSWORD_ENV} or run on a terminal to be prompted", file=sys.stderr)
        return 2
    try:
        ws_url(args.url, "/")  # validate the URL early
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    services = [s.strip() for s in args.services.split(",") if s.strip()]
    record = run_measurements(
        scenario=args.scenario, url=args.url, user=args.user, password=password,
        socket_path=args.socket, count=args.count, timeout_s=args.timeout,
        esp=args.esp, services=services)
    if args.out:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    if args.json:
        print(json.dumps(record, indent=2))
    else:
        print(render_table(record))
    failed = any(m["status"] == "error" for m in record["measurements"].values())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
