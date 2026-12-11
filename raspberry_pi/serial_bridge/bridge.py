#!/usr/bin/env python3
"""
Tankie serial bridge daemon — issue #29.

Holds the control-link serial port (default /dev/ttyS0, the Pi native
UART0 wired to the ESP8266; see conf/serial_bridge.yaml) exclusively and provides:
  * a reader thread  (NDJSON in from the ESP8266, seq/ack tracking, link health)
  * a writer thread  (250 ms keep-alive re-send of the active drive command)
  * a state store    (JSON file: last command, last state, link up/down)
  * a Unix socket    (the CLI sends commands to the daemon over this socket)

The ESP8266 firmware (tankie/serialproto.cpp) is the single hardened entry
point for motor/servo commands. This bridge is the Pi-side counterpart.

Protocol (NDJSON, one object per line, 921600 8N1):
  Pi  → ESP:  {"cmd":"drive","speed":50,"steer":0}
               {"cmd":"pan","angle":90}
               {"cmd":"tilt","angle":30}
               {"cmd":"pan-rel","delta":+20}         (issue #31)
               {"cmd":"tilt-rel","delta":-10}        (issue #31)
               {"cmd":"center"}                      (issue #31)
               {"cmd":"sweep","axis":"pan","from":0,"to":180,"steps":20}
               {"cmd":"stop"}
               {"cmd":"set_wifi","ssid":"tankie-lan","pass":"hunter2"}
               {"cmd":"set_wifi","ssid":"tankie-lan","pass":"hunter2","ip":"192.168.178.126","gateway":"192.168.178.1"}
               {"cmd":"set_wifi","reset":true}
               {"cmd":"get_wifi"}
               {"cmd":"reboot"}
                (issue #56: push WiFi config over the serial link, query it,
                 or reboot the ESP on demand)
                (issue #178: set_wifi is acked by the ESP like drive. The
                 reply is ok:true once the ESP acks the config, or ok:false
                 with the ESP's code and field. ssid and pass go out as raw
                 UTF-8; control characters and over-long lines are refused.)
               {"cmd":"set_ota_auth","user":"Tankie","password":"...","id":5}
                (issue #201: the OTA login; acked by the ESP, no reboot)

Client side (Unix socket, one JSON object per line; issue #193):
  {"cmd":"drive","speed":30,"steer":0,"src":"ui"}   src: brain|ai|ui|cli
  {"cmd":"control","drive":"ai","camera":"human","src":"ui"}   ui only
  {"cmd":"maintenance","enabled":true,"src":"ui"}             ui only
  Drive mode "ai": only brain/ai may drive and stop (the owner rule).
  Drive mode "human": only ui, and cli while maintenance is on.
  Camera commands (pan, tilt, ...) follow the camera mode the same way.
  A stop while drive mode is ai is the kill switch: stop + drive mode human.
  It comes from ui, or from cli while maintenance is on.
  A rejected command replies {"ok":false,"error":"...","code":"mode"} and
  writes nothing to the ESP. See docs/serial-protocol.md.
  Protocol version (issue #144, #200): the ESP's hello must report
  EXPECTED_PROTO. On a mismatch (or a missing proto) the bridge logs an error,
  publishes proto_ok:false and refuses motion (code "proto"); stop and state
  still work. See docs/serial-protocol.md.
  Hello request (issue #212): the bridge sends {"cmd":"hello"} after it opens
               the port, and once more if no hello came within
               Bridge.HELLO_RETRY_S. A bridge restart with the ESP still
               running then learns the proto too.
  ESP → Pi:   {"type":"hello","proto":2,"fw":"v0.1-serial"}
               {"type":"ack","seq":1}
               {"type":"error","seq":2,"code":"range","field":"speed"}
                (issue #106: the bridge waits (bounded, ack_timeout_ms) for
                 the matching ack/error before replying ok:true/ok:false to a
                 client — "ok" means the ESP executed the command)
               {"type":"ack","seq":3,"id":7} / {"type":"error",...,"id":7}
                (issue #137: every client command carries an integer "id"
                 that the ESP echoes; the bridge only resolves a client
                 command with a reply carrying its own id. Keep-alive drives
                 have no id, so their acks never satisfy a client command.)
               {"type":"watchdog"}
               {"type":"sweep","axis":"pan","done":true}   (issue #31)
               {"type":"state","seq":1,"battery":7.42,"speed":50,"steer":0,
                "pan":90,"tilt":90,"net_mode":"sta","net_ip":"192.168.1.42"}

Usage:
  python3 bridge.py [--config config.yaml] [--daemon]

  --daemon   Fork into the background (systemd uses this mode).
"""

import argparse
import contextlib
import json
import logging
import os
import signal
import socket
import struct
import sys
import threading
import time
from datetime import datetime, timezone

try:
    import serial
except ImportError:
    sys.exit("pyserial is required: pip3 install pyserial")

try:
    import yaml
except ImportError:
    yaml = None  # fall back to defaults if pyyaml is missing

log = logging.getLogger("tankie-bridge")

# ---------------------------------------------------------------------------
# Defaults (overridden by config.yaml)
# ---------------------------------------------------------------------------
DEFAULTS = {
    "serial_port": "/dev/ttyS0",
    "baud": 921600,
    "keepalive_ms": 250,
    # Issue #144: link liveness. When no line arrives from the ESP for this
    # long, the bridge marks the link down and fails closed (active drive
    # cleared, drive mode -> human, one stop). Every received line refreshes
    # the window. 0 disables the check. Must match the shipped yaml template
    # (pinned by tests/bridge_link_liveness_harness.py L1).
    "link_silence_ms": 3000,
    "ack_timeout_ms": 500,
    # Issue #98 (safety): if the client (brain) stops sending `drive`
    # commands for this long, the bridge clears the active drive and sends
    # one stop. This makes the bridge itself a safety net independent of the
    # brain (the primary net, but it sits *above* the bridge). Must be >> the
    # reflex tick period (10 Hz => 100 ms) so a live brain never trips it;
    # 5000 ms = 50 ticks of margin.
    "command_timeout_ms": 5000,
    # Issue #193: the same safety net for a drive that came from a human
    # source (ui, cli). A joystick refreshes its drive several times a
    # second, so 500 ms of silence means the operator let go (or the link
    # dropped). Used instead of command_timeout_ms when the active drive's
    # source class is human.
    "command_timeout_ms_human": 500,
    # Issue #193: drive/camera control modes ("ai" | "human") at start, and
    # the maintenance flag (cli counts as a human source while it is on).
    "control_start": {"drive": "human", "camera": "human"},
    "maintenance_start": False,
    # Issue #143: the state file lives on tmpfs (/run/tankie) so the steady-state
    # churn never touches the SD card. It is written at most once per
    # state_flush_ms window and only when the payload actually changed. A
    # one-shot copy is written to state_post_mortem_path at shutdown for
    # post-mortem inspection.
    "state_file": "/run/tankie/state.json",
    "state_flush_ms": 250,
    "state_post_mortem_path": "/var/lib/tankie/state.json",
    "socket_path": "/run/tankie/bridge.sock",
    "log_level": "INFO",

    # Autonomous drive profile (issue #31): clamp every `drive` from an AI
    # source (src brain/ai) that arrives on the bridge socket. The ESP cannot
    # tell AI from manual traffic, so the bridge enforces the limit. Only
    # tankie-serial --raw (direct serial port) bypasses the bridge and is not
    # clamped; the Pi UI sends src=ui through the bridge. Issue #192: human
    # sources (ui/cli) use human_profile instead, not auto_profile.
    "auto_profile": {
        "enabled": True,
        "max_speed": 40,
        "max_steer": 255,
    },
    # Issue #192: speed/steer limits for human sources (src ui/cli). Off by
    # default, full range when off.
    "human_profile": {
        "enabled": False,
        "max_speed": 255,
        "max_steer": 255,
    },
}

# Issue #192: every bridge socket command may carry "src". Known sources and
# their class: AI sources (auto_profile) and human sources (human_profile).
# A missing, unknown or non-string src is treated as "cli" (human).
SRC_CLASS = {"brain": "ai", "ai": "ai", "ui": "human", "cli": "human"}


def command_src(cmd):
    """Return (src, source_class) for a bridge socket command (issue #192).

    ``src`` is one of brain/ai/ui/cli; ``source_class`` is "ai" or "human".
    A missing, unknown or non-string src falls back to ("cli", "human").
    """
    src = cmd.get("src") if isinstance(cmd, dict) else None
    if not isinstance(src, str) or src not in SRC_CLASS:
        src = "cli"
    return src, SRC_CLASS[src]


# Issue #144 / #200: the protocol version this bridge speaks. The firmware
# reports it in hello ("proto"). It is a constant, not a config key: the bridge
# and firmware ship from one repo, and a config knob could switch the
# fail-closed check off silently.
EXPECTED_PROTO = 2

# Issue #193: control modes. drive and camera are each "ai" or "human".
CONTROL_MODES = ("ai", "human")
# Socket commands that only the UI, or cli with maintenance mode on, may send
# (never AI sources): network setup and reboot of the ESP.
# set_wifi (issue #178) and set_ota_auth (issue #201) are also admin: they are
# handled by _set_wifi() / _set_ota_auth(), which wait for the ESP ack outside
# _mode_lock.
ADMIN_CMDS = ("set_wifi", "get_wifi", "reboot", "set_ota_auth")
# Camera commands: gated by the camera mode.
CAMERA_CMDS = ("pan", "tilt", "pan-rel", "tilt-rel", "center", "sweep")


def _printable_ascii(text):
    """True when every character is printable ASCII (0x20..0x7e). Issue #201."""
    return all(0x20 <= ord(ch) <= 0x7E for ch in text)


# Issue #178: the firmware reads one line into a 256-byte buffer, so a line
# (without its newline) may hold at most 255 bytes.
ESP_LINE_MAX = 255

# Issue #161: the Unix socket (client <-> bridge) line cap and per-connection
# timeout. The serial wire has its own tighter limits (ESP_LINE_MAX on the
# write, 1024 on the read); these cap the *socket* buffer against a
# misbehaving client and bound a stuck connection. 8 KiB is ~30x above the
# largest real command (set_wifi, bounded by ESP_LINE_MAX).
SOCKET_LINE_MAX = 8192
SOCKET_TIMEOUT_S = 5.0


def _wire_line(obj):
    """Encode one NDJSON command line (no newline) as UTF-8 bytes.

    Non-ASCII characters go out as raw UTF-8, not as \\uXXXX escapes: the
    firmware's jsonGetString() copies bytes as they come and does not decode
    \\uXXXX, so an escaped SSID would be stored as "uXXXX" (issue #178). Only
    set_wifi can carry non-ASCII; the other commands are ASCII anyway.
    """
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _wifi_text_problem(value):
    """Return None if value may go to the ESP as a set_wifi string, else the
    reason. Control characters (0x00-0x1f, 0x7f) have no escape the firmware
    can decode, so they are refused. The reason names no value (issue #178).
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return "must not contain control characters"
    return None

def parse_control_start(cfg):
    """Validate control_start / maintenance_start (issue #193).

    Returns (control, maintenance). A missing key takes its default (human,
    False). An invalid value falls back to human / False with a warning, so a
    typo in the config can never start the bridge in ai mode by accident
    (unless the value is exactly "ai").
    """
    control = {"drive": "human", "camera": "human"}
    raw = cfg.get("control_start", DEFAULTS["control_start"])
    if not isinstance(raw, dict):
        log.warning("control_start must be a mapping (got %r); using human for drive and camera",
                    raw)
    else:
        for role in ("drive", "camera"):
            if role not in raw:
                continue
            if raw[role] in CONTROL_MODES:
                control[role] = raw[role]
            else:
                log.warning("control_start.%s=%r is not ai|human; using human", role, raw[role])
    maintenance = cfg.get("maintenance_start", False)
    if not isinstance(maintenance, bool):
        log.warning("maintenance_start=%r is not true|false; using false", maintenance)
        maintenance = False
    return control, maintenance


def load_config(path):
    """Load config.yaml, falling back to defaults for missing keys.

    Nested dicts (currently just `auto_profile`) are deep-merged so a
    partial override (e.g. only `max_speed`) keeps the other defaults.
    """
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path) and yaml:
        with open(path) as f:
            user_cfg = yaml.safe_load(f) or {}
        for key, val in user_cfg.items():
            if isinstance(val, dict) and isinstance(cfg.get(key), dict):
                merged = dict(cfg[key])
                merged.update(val)
                cfg[key] = merged
            else:
                cfg[key] = val
        log.info("loaded config from %s", path)
    elif path and os.path.exists(path) and not yaml:
        log.warning("pyyaml not installed — using defaults (config file %s ignored)", path)
    return cfg


# ---------------------------------------------------------------------------
# systemd notify + watchdog (issue #194)
# ---------------------------------------------------------------------------
# The unit is Type=notify with WatchdogSec=5. systemd restarts the bridge when
# it stops pinging, so a hung writer loop or a dead reader/socket thread is
# recovered without a human. While the bridge restarts, the ESP's 1 s serial
# watchdog stops the motors (no keep-alive arrives), so a restart is a stop.
#
# Dependency-free sd_notify: one datagram to $NOTIFY_SOCKET (AF_UNIX, SOCK_DGRAM).
# Leading "@" means the Linux abstract namespace.
DEFAULT_WATCHDOG_INTERVAL_S = 2.5  # half of the unit's WatchdogSec=5


def sd_notify(state):
    """Send one sd_notify state string (e.g. "READY=1"). Never raises.

    Returns True if the datagram was sent. A no-op (returns False) when
    NOTIFY_SOCKET is unset, i.e. when not started by systemd.
    """
    try:
        addr = os.environ.get("NOTIFY_SOCKET")
        if not addr:
            return False
        if addr[0] == "@":
            addr = "\0" + addr[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            # Non-blocking: a full receiver queue drops this ping instead of
            # stalling the writer loop. The next ping comes within the interval.
            s.setblocking(False)
            s.sendto(state.encode(), addr)
        return True
    except Exception as e:  # OSError, ValueError, ... — notify must never crash the bridge
        log.debug("sd_notify(%r) not delivered: %s", state, e)
        return False


def watchdog_interval_s():
    """Seconds between WATCHDOG=1 pings, or None when pings are not wanted.

    Reads WATCHDOG_USEC (set by systemd from WatchdogSec) and pings at half
    that period, so at most two pings per WatchdogSec. A missing or invalid
    value gives DEFAULT_WATCHDOG_INTERVAL_S. A WATCHDOG_PID that names another
    process means this process must not ping (systemd's rule).
    """
    wd_pid = os.environ.get("WATCHDOG_PID")
    if wd_pid:
        try:
            if int(wd_pid) != os.getpid():
                return None
        except ValueError:
            return None
    try:
        usec = int(os.environ.get("WATCHDOG_USEC", "0"))
    except ValueError:
        usec = 0
    if usec <= 0:
        return DEFAULT_WATCHDOG_INTERVAL_S
    return usec / 2e6


# ---------------------------------------------------------------------------
# State store
# ---------------------------------------------------------------------------
class StateStore:
    """Thread-safe JSON state store (issue #143).

    The in-memory state is the source of truth and is updated immediately on
    every ``update()``. The on-disk file (on tmpfs, ``/run/tankie``) is written
    at most once per ``flush_ms`` window and only when the payload - the state
    minus the volatile ``updated_at`` stamp - actually changed, so the steady
    state churn (10 Hz reflex traffic plus the ESP's 1 Hz state broadcast) no
    longer rewrites the file dozens of times a second.

    ``updated_at`` keeps bumping on every dirty update, so it reflects the
    last time the state was updated, not the last time the file was written.
    A one-shot copy is written to ``post_mortem_path`` at shutdown
    (``post_mortem()``) for post-mortem inspection, since tmpfs is cleared on
    reboot.
    """

    def __init__(self, path, flush_ms=250, post_mortem_path=None):
        self.path = path
        self.flush_ms = flush_ms
        self.post_mortem_path = post_mortem_path
        self._lock = threading.Lock()
        self._state = {
            "link_up": False,
            # Issue #144: wall-clock ISO of the last line received from the
            # ESP (null until the first line arrives).
            "last_rx_at": None,
            "last_ack_ms": 0,
            "last_seq": 0,
            "last_command": None,
            "last_state": None,
            "watchdog_fired": False,
            "command_timeout_fired": False,
            "proto": None,       # ESP's hello proto (None until a hello arrives)
            "proto_ok": None,    # True/False after a hello; None before one
            "updated_at": None,
        }
        self._dirty = False
        self._last_written_payload = None
        # -inf: nothing was written yet, so the first dirty tick may flush.
        self._last_flush = float("-inf")
        self._ensure_dir()

    def _ensure_dir(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)

    def _payload(self):
        """The state without the volatile ``updated_at`` stamp."""
        return {k: v for k, v in self._state.items() if k != "updated_at"}

    def update(self, **kwargs):
        with self._lock:
            self._state.update(kwargs)
            self._state["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._dirty = True

    def _write_locked(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._state, f, indent=2)
        os.replace(tmp, self.path)
        self._last_written_payload = self._payload()
        self._dirty = False

    def maybe_flush(self, now=None):
        """Flush if dirty, the interval has elapsed, and the payload changed.

        Called from the writer loop each keep-alive tick. Returns True when a
        file write happened.
        """
        if now is None:
            now = time.monotonic()
        with self._lock:
            if not self._dirty:
                return False
            if now - self._last_flush < self.flush_ms / 1000.0:
                return False
            if self._payload() == self._last_written_payload:
                # Only ``updated_at`` moved since the last write: nothing to do.
                self._dirty = False
                self._last_flush = now
                return False
            self._write_locked()
            self._last_flush = now
            return True

    def flush(self):
        """Force a flush regardless of the interval (used at shutdown)."""
        with self._lock:
            if not self._dirty:
                return False
            if self._payload() == self._last_written_payload:
                self._dirty = False
                return False
            self._write_locked()
            return True

    def post_mortem(self):
        """Copy the current state to the durable path (best effort, at shutdown)."""
        if not self.post_mortem_path:
            return False
        with self._lock:
            snapshot = dict(self._state)
        try:
            d = os.path.dirname(self.post_mortem_path)
            if d:
                os.makedirs(d, exist_ok=True)
            tmp = self.post_mortem_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(snapshot, f, indent=2)
                f.flush()
                os.fsync(f.fileno())  # a power cut must not truncate the copy
            os.replace(tmp, self.post_mortem_path)
            try:
                dfd = os.open(d or ".", os.O_RDONLY)
                try:
                    os.fsync(dfd)  # the rename itself must survive a power cut
                finally:
                    os.close(dfd)
            except OSError:
                pass  # best-effort: the copy already succeeded
            return True
        except OSError as e:
            log.warning("post-mortem state copy failed: %s", e)
            return False

    def read(self):
        with self._lock:
            return dict(self._state)


# ---------------------------------------------------------------------------
# Bridge
# ---------------------------------------------------------------------------
class Bridge:
    """
    The serial bridge daemon.

    Threads:
      _reader_thread  — reads NDJSON lines from the ESP8266
      _writer_thread  — re-sends the active drive command (keep-alive)
      _socket_thread  — accepts CLI commands over the Unix socket

    systemd watchdog (issue #194): _writer_loop sends WATCHDOG=1 at most
    twice per WatchdogSec, and only while the bridge is healthy (see
    _watchdog_ping). A hung writer loop or a dead reader/socket thread
    stops the pings, and systemd restarts the bridge.
    """

    # Issue #212: seconds to wait for the ESP's hello before one retry request.
    HELLO_RETRY_S = 3.0

    def __init__(self, cfg):
        self.cfg = cfg
        self.state = StateStore(
            cfg["state_file"],
            flush_ms=cfg.get("state_flush_ms", DEFAULTS["state_flush_ms"]),
            post_mortem_path=cfg.get(
                "state_post_mortem_path", DEFAULTS["state_post_mortem_path"]),
        )
        self._stop = threading.Event()
        # Issue #194: watchdog pings. None = no pings (not under systemd's
        # watchdog). The threads are set in start(); _watchdog_healthy()
        # checks them only once they exist.
        self._wd_interval = watchdog_interval_s()
        self._last_wd_ping = None
        self._reader_thread = None
        self._socket_thread = None
        self._active_drive = None      # {"speed": int, "steer": int} or None
        self._active_drive_lock = threading.Lock()
        self._last_send_ms = 0
        # Issue #98: wall-clock ms of the last `drive` command received from a
        # client (set in _dispatch, read by _writer_loop). Guarded by
        # _active_drive_lock (one logical unit with _active_drive).
        self._last_cmd_ms = 0
        # Issue #106: ack/error correlation. The ESP replies to every command
        # with either {"type":"ack","seq":N} or {"type":"error","seq":N,...}.
        # _dispatch() waits (bounded, ack_timeout_ms) for the reply and
        # reports it in the response — so "ok" means *the ESP executed the
        # command*, not merely "bytes hit the serial buffer".
        # Issue #137: a single shared slot let a leftover keep-alive ack (or
        # another client's ack) confirm a later command. Each client command
        # now gets a unique integer "id", echoed by the ESP, and _pending maps
        # id -> waiter. The reader thread completes only the waiter whose id
        # matches; replies without a registered id are ignored.
        self._pending = {}
        self._next_id = 1
        self._ack_lock = threading.Lock()   # guards _pending, _next_id and _wifi_waiter
        # Issue #199 (part 2): the firmware's wifi reply carries no request id, so
        # get_wifi uses one slot. _wifi_query_lock allows one get_wifi at a time;
        # _wifi_waiter (guarded by _ack_lock) is the waiter the reader completes.
        self._wifi_query_lock = threading.Lock()
        self._wifi_waiter = None
        self._write_lock = threading.Lock() # one NDJSON line on the wire at a time
        self._serial = None
        # Issue #161: persistent receive buffer for chunked serial reads
        # (reader thread only; see _read_line). Reset on (re)connect.
        self._rx_buf = b""
        self._sock = None
        # Guards the self._serial reference (stop() may race the worker threads).
        self._serial_lock = threading.Lock()
        # Issue #193: control modes. _control["drive"] is guarded by
        # _active_drive_lock (the drive check, the _active_drive update and the
        # drive send form one critical section with a mode switch). _control
        # ["camera"] and _maintenance are guarded by _mode_lock. Lock order:
        # _active_drive_lock -> _mode_lock -> _ack_lock/_serial_lock/_write_lock.
        self._mode_lock = threading.Lock()
        self._control, self._maintenance = parse_control_start(cfg)
        # Issue #144 / #200: protocol check, set by the reader thread on hello.
        # _proto_ok is None until a hello arrives (unknown: motion is not
        # blocked, see _proto_denial_locked), True when the proto matches, and
        # False on a mismatch or a missing proto (motion refused). Guarded by
        # _mode_lock.
        self._proto = None
        self._proto_ok = None
        # Time of the last "rejected" info log (rate limit, see _reject).
        self._last_reject_log = float("-inf")
        # Issue #212: the bridge asks for hello itself. _hello_requested_at is
        # the monotonic time of the request sent by start() (None before it);
        # the writer loop re-sends once if no hello has arrived after
        # _hello_retry_s. Written before the worker threads start, and
        # afterwards by _writer_loop and by the reader thread's serial
        # recovery path (_reopen_serial_with_backoff); both are atomic
        # attribute stores and a stale read costs at most one extra idempotent
        # hello request, so no lock is needed.
        self._hello_requested_at = None
        self._hello_retried = False
        self._hello_retry_s = self.HELLO_RETRY_S
        # Issue #144: link liveness. _last_rx_at is the monotonic time of the
        # last line received from the ESP (any line counts, JSON or not);
        # _last_rx_wall is its wall-clock ISO form for the state file;
        # _rx_wall_published is the value already published there. Written by
        # the reader thread, read by _check_link_silence in the writer loop:
        # atomic attribute stores, no lock needed (same reasoning as above).
        self._last_rx_at = None
        self._last_rx_wall = None
        self._rx_wall_published = None
        self._link_silence_s = self.cfg["link_silence_ms"] / 1000.0

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        log.info("starting bridge: port=%s baud=%d keepalive=%dms",
                 self.cfg["serial_port"], self.cfg["baud"], self.cfg["keepalive_ms"])
        self._open_serial()
        # Issue #144: seed the liveness window at open. An ESP that keeps the
        # port open but never sends a line goes down after link_silence_s
        # instead of reporting link-up forever (issue #144).
        self._last_rx_at = time.monotonic()
        # Issue #212: the ESP sends hello only at boot. Ask for it now, so a
        # bridge restart while the ESP keeps running still learns the proto.
        # Firmware without the command ignores the line.
        self._hello_requested_at = time.monotonic()
        self._send_hello_request()
        self._create_socket()
        self.state.update(link_up=True)
        self._publish_control()
        log.info("control: drive=%s camera=%s maintenance=%s",
                 self._control["drive"], self._control["camera"], self._maintenance)

        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._writer_thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._socket_thread = threading.Thread(target=self._socket_loop, daemon=True)
        # Issue #194: serial is open and the socket is listening (bound in
        # _create_socket). READY=1 goes out before the worker threads start,
        # so the writer loop's first WATCHDOG=1 can never precede it.
        sd_notify("READY=1")
        self._reader_thread.start()
        self._writer_thread.start()
        self._socket_thread.start()
        log.info("bridge started")

    def stop(self):
        log.info("stopping bridge")
        sd_notify("STOPPING=1")
        self._stop.set()
        if self._serial:
            try:
                self._send_line({"cmd": "stop"})
            except Exception:
                pass
        with self._serial_lock:
            ser, self._serial = self._serial, None
        if ser:
            ser.close()
        if self._sock:
            self._sock.close()
            try:
                os.unlink(self.cfg["socket_path"])
            except OSError:
                pass
        self.state.update(link_up=False)
        # Issue #143: final flush of the tmpfs state file, then a one-shot copy
        # to the durable path for post-mortem inspection (tmpfs is gone on reboot).
        self.state.flush()
        self.state.post_mortem()
        log.info("bridge stopped")

    # -- serial I/O ----------------------------------------------------------

    def _connect_serial(self) -> bool:
        """Open the serial port. Returns True on success, False on failure.

        Non-fatal so it can be called from both start() (which exits on
        failure) and the reader loop's recovery path (which retries with
        backoff). Swaps the handle under _serial_lock and closes the old one,
        so a runtime link drop never leaves two handles open (issue #161).
        """
        port = self.cfg["serial_port"]
        if not os.path.exists(port):
            log.error("serial port %s not found", port)
            return False
        try:
            ser = serial.Serial(port, self.cfg["baud"], timeout=0.1)
            ser.reset_input_buffer()
        except Exception as e:
            log.error("failed to open serial port %s: %s", port, e)
            return False
        with self._serial_lock:
            old, self._serial = self._serial, ser
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self._rx_buf = b""
        log.info("opened %s @ %d baud", port, self.cfg["baud"])
        return True

    def _open_serial(self):
        if not self._connect_serial():
            sys.exit(1)

    def _send_line(self, obj):
        """Write one NDJSON command line to the ESP (UTF-8, see _wire_line).

        Returns True if the bytes were written (and flushed), False if the
        serial handle is closed/None — in which case the line was silently
        dropped and the caller must not report success (issue #106).
        """
        line = _wire_line(obj) + b"\n"
        with self._serial_lock:
            ser = self._serial
        if ser is None:
            return False
        with self._write_lock:
            ser.write(line)
            ser.flush()
        return True

    def _send_hello_request(self):
        """Issue #212: ask the ESP to re-send its hello line. Only a serial
        write; no ack is awaited (the hello line is the reply)."""
        try:
            if not self._send_line({"cmd": "hello"}):
                log.warning("hello request not sent: serial link is down")
        except Exception as e:
            log.error("hello request failed: %s", e)

    def _maybe_retry_hello(self, now):
        """Issue #212: send the hello request once more if no hello has arrived
        within _hello_retry_s of the first request. `now` is a monotonic time
        (injected by tests). Called from _writer_loop. It takes no lock; the
        read of _proto_ok is a single attribute read, and a stale read can only
        cause one extra request."""
        if self._hello_retried or self._hello_requested_at is None:
            return
        if self._proto_ok is not None:
            return  # a hello arrived: no retry
        if now - self._hello_requested_at < self._hello_retry_s:
            return
        self._hello_retried = True
        log.info("no hello from ESP after %.1f s: requesting it once more",
                 self._hello_retry_s)
        self._send_hello_request()

    # -- control modes (issue #193) ------------------------------------------
    #
    # Who may control the drive or the camera right now:
    #   ai mode     -> AI-class sources (brain, ai)
    #   human mode  -> ui, plus cli while maintenance mode is on
    # The owner check always runs under the lock that guards the mode it reads
    # (see __init__). A rejected command returns code=mode and writes nothing.

    def _owns_locked(self, role, src):
        """May src control role ("drive" or "camera") now? Caller holds _mode_lock
        (and _active_drive_lock too when role is "drive")."""
        if self._control[role] == "ai":
            return SRC_CLASS[src] == "ai"
        return src == "ui" or (src == "cli" and self._maintenance)

    def _mode_denial_locked(self, role, src, what):
        """Return the code=mode rejection if src may not <what> now, else None.
        Same locks as _owns_locked."""
        if self._owns_locked(role, src):
            return None
        mode = self._control[role]
        msg = "%s is in %s mode; src=%s may not %s" % (role, mode, src, what)
        if src == "cli" and mode == "human" and not self._maintenance:
            msg += " (maintenance mode is off)"
        return self._reject(msg)

    def _proto_denial_locked(self, what):
        """Return the code=proto rejection if the ESP's proto is known to differ
        from EXPECTED_PROTO, else None (issue #144, #200). Caller holds _mode_lock.

        Fail closed: after a mismatch or a missing proto, every motion command
        is refused. Before the first hello (_proto_ok is None) motion is allowed:
        the bridge asks for hello on start and once more after 3 s (issue #212),
        but a firmware without the hello command never answers, so the proto
        can stay unknown. The bridge does not fail closed on that (a decision
        for later).
        """
        if self._proto_ok is not False:
            return None
        return self._reject(
            "%s refused: ESP firmware proto=%s, bridge expects proto=%d "
            "(flash matching firmware)" % (what, self._proto, EXPECTED_PROTO),
            code="proto")

    def _reject(self, msg, code="mode"):
        """Build the reply for a rejected command (issue #193). Logged at info
        but at most once a second: the brain may retry at 10 Hz. code is
        "mode" (control modes) or "proto" (protocol mismatch, issue #200)."""
        now = time.monotonic()
        if now - self._last_reject_log >= 1.0:
            self._last_reject_log = now
            log.info("rejected: %s", msg)
        else:
            log.debug("rejected: %s", msg)
        return {"ok": False, "error": msg, "code": code}

    def _publish_control(self):
        """Write control + maintenance to the state store; return the control dict.

        The snapshot and the write happen under the mode locks, so a later
        publish can never be overwritten by an earlier one.
        """
        with self._active_drive_lock:
            with self._mode_lock:
                control = dict(self._control)
                self.state.update(control=control, maintenance=self._maintenance)
        return control

    def _stop_for_mode_change(self, change):
        """Run a mode change and, if it needs one, stop the motors (issue #193).

        ``change()`` runs under _active_drive_lock, applies the new mode and
        returns True when the motors must stop. Then _active_drive is cleared
        and one stop is written under the same lock, so no keep-alive and no
        drive can be written after it. The ack is awaited after the lock is
        released. Returns the ack result, or None when no stop was needed.

        The control state is published in a finally, so state.json matches the
        in-memory mode even when the stop write raises.
        """
        sent = None
        with self._cmd_waiter("stop") as (cid, waiter):
            try:
                with self._active_drive_lock:
                    if change():
                        self._active_drive = None
                        sent = self._send_line({"cmd": "stop", "id": cid})
            finally:
                self._publish_control()
            if sent is None:
                return None
            return self._ack_result("stop", sent, waiter)

    # -- autonomous drive profile (issue #31) --------------------------------
    #
    # The ESP8266 cannot distinguish AI-issued `drive` from manual `drive`.
    # The bridge is therefore the enforcement layer for the speed/steer
    # limit: _dispatch clamps every `drive` that arrives on the bridge socket.
    # Issue #192: the profile depends on the command's source class — AI
    # sources (brain, ai) use auto_profile, human sources (ui, cli) use
    # human_profile. Only tankie-serial --raw (direct serial port) bypasses
    # the bridge and is not clamped; the Pi UI goes through it (src=ui). The
    # 250 ms keep-alive re-sends the CLAMPED values, so the ESP never sees an
    # over-limit value from a socket client.
    def _clamp_drive(self, speed, steer, src_class="ai"):
        """Clamp speed/steer to the profile of src_class. Returns (speed, steer, clamped).

        src_class is "ai" (auto_profile, the default) or "human" (human_profile).
        """
        if src_class == "ai":
            prof = self.cfg.get("auto_profile") or {}
            default_speed = 40
        else:
            prof = self.cfg.get("human_profile") or {}
            default_speed = 255
        if not prof.get("enabled", False):
            return speed, steer, None
        max_speed = int(prof.get("max_speed", default_speed))
        max_steer = int(prof.get("max_steer", 255))
        clamped = None
        new_speed = max(-max_speed, min(max_speed, speed))
        new_steer = max(-max_steer, min(max_steer, steer))
        if new_speed != speed or new_steer != steer:
            clamped = {"speed": new_speed, "steer": new_steer}
        return new_speed, new_steer, clamped

    def _read_line(self):
        """Read one complete line from the serial port (blocking with timeout).

        Reads in chunks (not one byte per syscall) into the persistent
        ``_rx_buf`` so a chunk carrying several lines is not lost (issue #161).
        Returns the line (str), or ``None`` once ``_stop`` is set so the reader
        thread exits cleanly instead of only via the error path.
        """
        while True:
            if self._stop.is_set():
                return None
            nl = self._rx_buf.find(b"\n")
            if nl != -1:
                line, self._rx_buf = self._rx_buf[:nl], self._rx_buf[nl + 1:]
                return line.decode("utf-8", errors="replace").rstrip("\r\n")
            if len(self._rx_buf) > 1024:
                line, self._rx_buf = self._rx_buf[:1024], b""
                return line.decode("utf-8", errors="replace")
            with self._serial_lock:
                ser = self._serial
            if ser is None:
                # handle closed (stop or reopen in progress): wait, then
                # re-check _stop
                if self._stop.wait(0.05):
                    return None
                continue
            # Read only what is available (ser.in_waiting) so a short ESP line
            # is returned the moment it arrives. ser.read(256) blocked for the
            # full 0.1 s port timeout on every line (ESP lines are <= 255 bytes,
            # so the 256th byte never arrives in time) -- a ~100 ms regression
            # on the reflex hot path (issue #161 review).
            n = ser.in_waiting
            if n:
                self._rx_buf += ser.read(min(n, 4096))
                continue
            # Nothing available yet: brief pause, then re-check _stop.
            if self._stop.wait(0.01):
                return None

    @staticmethod
    def _extract_json(line):
        """Pull the first parseable JSON object out of a serial line.

        Returns the parsed object, or None if the line carries no valid
        JSON object. After an ESP8266 reset the UART carries a burst of
        non-newline boot noise immediately before the first protocol line,
        so a single "line" (bytes up to the first newline) can look like
        b"\x00\xff...garbage...{\\"type\\":\\"hello\\",...}" — the hello and the
        garbage share one line (issue #57). The old startswith("{") gate
        dropped those, which silently lost the hello handshake (and with it
        the proto check) after every reboot.

        Scan for "{" and try json.loads on the remainder; on a parse error
        (e.g. a stray brace inside the garbage broke the span) fall through
        to the next "{" and retry.
        """
        i = line.find("{")
        while i != -1:
            try:
                return json.loads(line[i:])
            except json.JSONDecodeError:
                pass
            i = line.find("{", i + 1)
        return None

    # -- reader thread -------------------------------------------------------

    def _reader_loop(self):
        while not self._stop.is_set():
            try:
                line = self._read_line()
            except Exception as e:
                log.error("read error: %s — reopening serial", e)
                self.state.update(link_up=False)
                if not self._reopen_serial_with_backoff():
                    break  # _stop was set during recovery
                continue

            if line is None:
                break  # _stop set -> clean exit
            # issue #57: the ESP emits a burst of non-newline boot noise right
            # before its first protocol line after a reset, so garbage and a
            # real message (e.g. the hello handshake) can share one line.
            # Extract the first parseable JSON object instead of requiring
            # the line to start with "{" (which dropped the hello, and with
            # it the proto check, after every ESP reboot).
            if not line:
                continue
            log.debug("rx: %r", line)
            # Issue #144: liveness stamp. Any non-empty line proves the ESP
            # is alive (empty lines carry no payload and do not refresh it).
            # Plain attribute stores (atomic, no lock -- same reasoning as
            # _hello_requested_at): _check_link_silence in the writer loop
            # reads them and publishes the wall-clock form to the state file,
            # so the reader hot path stays free of state writes (#143).
            self._last_rx_at = time.monotonic()
            self._last_rx_wall = datetime.now(timezone.utc).isoformat(
                timespec="seconds")

            msg = self._extract_json(line)
            if msg is None:
                continue  # non-JSON (debug output, etc.)

            mtype = msg.get("type")
            now_ms = int(time.time() * 1000)

            if mtype == "hello":
                self._on_hello(msg)

            elif mtype == "ack":
                self._on_ack(msg)

            elif mtype == "error":
                self._on_error(msg)

            elif mtype == "wifi":
                self._on_wifi(msg)

            elif mtype == "watchdog":
                log.warning("watchdog fired on ESP")
                self.state.update(watchdog_fired=True)

            elif mtype == "state":
                self._on_state(msg)

    def _reopen_serial_with_backoff(self) -> bool:
        """Reopen the serial port with exponential backoff after a read failure.

        Issue #161: the old loop retried the same (broken) handle forever.
        This closes it, resets the receive buffer and the hello handshake (the
        ESP may have rebooted, so the proto is re-learned from a fresh hello),
        and retries the connect until it succeeds or _stop is set.

        Returns True once the port is open again (and a hello re-requested),
        False if _stop was set during recovery.
        """
        delay = 1.0
        while not self._stop.is_set():
            # Reset the proto handshake under the same lock _on_hello uses so a
            # concurrent drive check never sees a torn state.
            with self._mode_lock:
                self._proto = None
                self._proto_ok = None
            self._hello_retried = False
            self._hello_requested_at = time.monotonic()
            if self._connect_serial():
                # Re-request the hello handshake. link_up is set by _on_hello
                # once the ESP acks it, and by _check_link_silence once a line
                # arrives within link_silence_ms, so a dead ESP (port open but
                # silent) does not report link-up with an unestablished
                # protocol (issue #161 review, issue #144). The recovery path
                # intentionally does NOT reset _last_rx_at: a dropped-then-dead
                # link keeps its stale stamp and stays down until a line
                # proves the ESP is alive again. The fresh-start path (start())
                # seeds _last_rx_at, so a port that opens but stays silent goes
                # down after the link_silence_ms grace period instead of
                # reporting link-up forever.
                self._send_hello_request()
                log.info("serial link re-opened; awaiting hello handshake")
                return True
            log.warning("serial reopen failed; retrying in %.0fs", delay)
            if self._stop.wait(delay):
                return False
            delay = min(delay * 2, 30.0)
        return False

    # -- writer thread (keep-alive) ------------------------------------------

    def _check_command_timeout(self):
        """Safety net (issue #98): stop the tank if the client goes silent.

        The brain's reflex loop is the primary safety net, but it sits
        *above* the bridge. If the brain process dies (crash / OOM /
        SIGKILL) while the tank is driving, the bridge would otherwise keep
        re-sending the last non-zero ``drive`` forever (re-arming the ESP
        1000 ms watchdog on every send), and the tank would drive
        indefinitely. This makes the bridge itself a safety net: no new
        ``drive`` command within the timeout => clear the active drive and send
        one stop. The timeout is ``command_timeout_ms`` for an AI drive and
        ``command_timeout_ms_human`` (500 ms) for a human drive (issue #193).
        These automatic stops stay on in every mode: they are failsafes.

        A live brain sends ``drive`` every reflex tick (10 Hz => 100 ms), far
        inside the timeout, so normal operation is unaffected. The clear +
        stop happen atomically under ``_active_drive_lock`` so a concurrent
        ``_dispatch`` drive either re-arms the timestamp (client alive) or is
        issued after we've stopped (client re-issued a command) — both
        correct.
        """
        now_ms = int(time.time() * 1000)
        with self._active_drive_lock:
            drive = self._active_drive
            if not drive:
                return
            if int(drive.get("speed", 0)) == 0 and int(drive.get("steer", 0)) == 0:
                return  # already stopped — nothing to time out
            # Issue #193: a drive from a human source (ui, cli) uses the shorter
            # human timeout. Only "human" gets it; a drive without a class
            # keeps the AI timeout (dispatch always sets the class).
            if drive.get("class") == "human":
                timeout_ms = int(self.cfg.get("command_timeout_ms_human", 500))
            else:
                timeout_ms = int(self.cfg.get("command_timeout_ms", 5000))
            if now_ms - self._last_cmd_ms <= timeout_ms:
                return  # still fresh — the client is alive
            self._active_drive = None
            stale_ms = now_ms - self._last_cmd_ms
            try:
                self._send_line({"cmd": "drive", "speed": 0, "steer": 0})
            except Exception as e:
                log.error("command-timeout stop send failed: %s", e)
        log.warning("command timeout: no drive command for %d ms (limit %d ms, "
                    "%s source) — cleared active drive and sent stop (issue #98, #193)",
                    stale_ms, timeout_ms, drive.get("class", "ai"))
        self.state.update(command_timeout_fired=True)

    def _check_link_silence(self, now=None):
        """Issue #144: link liveness -- fail closed when the ESP goes quiet.

        The reader stamps ``_last_rx_at`` (monotonic) and ``_last_rx_wall``
        (ISO) with every line it receives; any line counts, JSON or not. When
        no line arrives for ``link_silence_s`` the link is down: clear the
        active drive, switch the drive mode to human (the safest default, like
        the kill switch) and write one best-effort stop -- the same fail-closed
        pattern a protocol mismatch uses. When a line arrives again the link
        comes back up; the drive mode stays human until the user or the ESP
        switches it back. Transitions fire once: an already-down link (e.g. a
        read error re-opened the port but nothing arrived) does not re-send the
        stop every tick, and the reopen path deliberately keeps the stale stamp
        so a dropped-then-dead link stays down (issue #161 review).

        Also publishes ``last_rx_at`` (the wall-clock form) to the state store,
        at most once per value -- the second-truncated ISO string changes at
        most 1 Hz, so the #143 change detection keeps the write rate low.

        The transition is computed from ``state.link_up`` and committed after
        the locks are released, so small race windows remain: a line arriving
        between the release and the commit can be clobbered (and flipped back
        by the next tick), a final in-flight tick can set the link up after
        ``stop()``, and a keep-alive failure can be undone by the next tick
        while lines still arrive. All are self-healing and cosmetic -- the
        next tick settles the value.

        Called from the writer loop with an injected monotonic ``now``.
        """
        if now is None:
            now = time.monotonic()
        if (self._last_rx_wall is not None
                and self._last_rx_wall != self._rx_wall_published):
            try:
                self.state.update(last_rx_at=self._last_rx_wall)
                self._rx_wall_published = self._last_rx_wall
            except Exception as e:
                log.warning("last_rx_at state write failed: %s", e)
        if self._link_silence_s <= 0:
            return  # the check is disabled (link_silence_ms: 0)
        last = self._last_rx_at
        if last is None:
            return  # the port never opened (or was never connected): no verdict
        link_up = bool(self.state.read().get("link_up"))
        alive = (now - last) <= self._link_silence_s
        if alive == link_up:
            return  # no transition
        if alive:
            # A line arrived within the window again: the link is back up.
            # (Nothing else to fail open -- the drive mode stays human until
            # the user or the ESP switches it back.)
            log.info("link up: ESP line received within %.1f s",
                     self._link_silence_s)
            self.state.update(link_up=True)
            return
        # Silence longer than the window: fail closed, like a mismatch (#144).
        switched = False
        with self._active_drive_lock:
            with self._mode_lock:
                switched = self._control["drive"] != "human"
                if switched:
                    self._control["drive"] = "human"
            self._active_drive = None
            stop_sent = False
            try:
                stop_sent = bool(self._send_line({"cmd": "stop"}))
            except Exception as e:
                log.error("stop after link silence failed: %s", e)
        if switched:
            self._publish_control()  # re-takes both locks; release first
        self.state.update(link_up=False)
        log.warning("link down: no ESP line for %.1f s (> %.1f s) -- drive "
                    "cleared, drive mode human, %s",
                    now - last, self._link_silence_s,
                    "stop sent" if stop_sent else "stop NOT sent")

    def _writer_loop(self):
        keepalive_s = self.cfg["keepalive_ms"] / 1000.0
        while not self._stop.is_set():
            # Issue #98 (safety): if the client stopped sending `drive`
            # commands, clear the active drive and send one stop BEFORE we
            # would re-send a stale non-zero drive.
            self._check_command_timeout()
            # Issue #138: read AND send under _active_drive_lock so a zero
            # drive dispatched concurrently cannot be overtaken by a stale
            # non-zero keep-alive write.
            with self._active_drive_lock:
                drive = dict(self._active_drive) if self._active_drive else None

                if drive:
                    now_ms = int(time.time() * 1000)
                    if now_ms - self._last_send_ms >= self.cfg["keepalive_ms"]:
                        try:
                            self._send_line({"cmd": "drive",
                                             "speed": drive["speed"],
                                             "steer": drive["steer"]})
                            self._last_send_ms = now_ms
                        except Exception as e:
                            log.error("keep-alive send failed: %s", e)
                            self.state.update(link_up=False)

            # Issue #144: fail the link closed when the ESP goes quiet.
            self._check_link_silence(time.monotonic())
            self._maybe_retry_hello(time.monotonic())
            self._watchdog_ping()
            # Issue #143: piggyback the state-file flush on the keep-alive tick
            # so the file is written at most once per window and only when the
            # payload actually changed. An OSError (e.g. a full tmpfs) must not
            # kill the writer thread: log it, keep the store dirty and retry on
            # the next tick.
            try:
                self.state.maybe_flush()
            except OSError as e:
                log.warning("state flush failed, will retry: %s", e)
            time.sleep(keepalive_s)

    def _watchdog_healthy(self):
        """True when the safety threads are alive (issue #194).

        Reads only thread-liveness flags and the stop event: no bridge lock,
        so the ping can never wait on a lock or an ack. A thread that is
        None has not been started yet and is not checked.
        """
        if self._stop.is_set():
            return False
        for t in (self._reader_thread, self._socket_thread):
            if t is not None and not t.is_alive():
                return False
        return True

    def _watchdog_ping(self):
        """Send WATCHDOG=1 from the writer loop, only while healthy (issue #194).

        Called once per writer tick, after the command-timeout check and the
        keep-alive, so a ping shows that this loop ran its safety work. If the
        loop is stuck (for example in a serial write) or a monitored thread has
        died, no ping is sent and systemd restarts the bridge. Pings are
        rate-limited to the interval from WATCHDOG_USEC (half of WatchdogSec).
        A failed send is retried on the next tick and does not raise.
        """
        if self._wd_interval is None:
            return
        now = time.monotonic()
        if self._last_wd_ping is not None and now - self._last_wd_ping < self._wd_interval:
            return
        if not self._watchdog_healthy():
            return
        if sd_notify("WATCHDOG=1"):
            self._last_wd_ping = now

    def _register(self, cmd_name):
        """Allocate a request id and a waiter for one client command (issue #137).

        Called before the line is sent, so a reply that arrives immediately
        after the write already finds its waiter.
        """
        with self._ack_lock:
            cid = self._next_id
            self._next_id = cid + 1 if cid < 2**31 - 1 else 1
            waiter = {"cmd": cmd_name, "event": threading.Event(), "reply": None}
            self._pending[cid] = waiter
        return cid, waiter

    def _complete(self, msg, reply):
        """Reader thread: hand a reply to the waiter that owns its id (issue #137).

        Replies without an integer id (keep-alive acks, boot-time acks) and
        replies whose waiter already timed out are ignored, so they can never
        confirm a client command.
        """
        cid = msg.get("id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            return
        with self._ack_lock:
            waiter = self._pending.pop(cid, None)
            if waiter is not None:
                waiter["reply"] = reply
                waiter["event"].set()
        if waiter is None:
            log.debug("reply for unknown/expired id=%d ignored", cid)

    def _on_ack(self, msg):
        """Reader thread: the ESP confirmed a command (issue #106, #137).

        The ack completes only the client command whose id it echoes.
        last_seq / last_ack_ms are updated for every ack, keep-alive included.
        """
        seq = msg.get("seq", 0)
        log.debug("ack seq=%d id=%r", seq, msg.get("id"))
        self._complete(msg, {"ok": True, "seq": seq})
        self.state.update(last_ack_ms=int(time.time() * 1000), last_seq=seq)

    def _on_error(self, msg):
        """Reader thread: the ESP rejected a command (issue #106, #137).

        The ESP emits this instead of an ack for the rejected command (e.g.
        code=range); it completes only the waiter whose id it echoes.
        """
        log.warning("error from ESP: code=%s field=%s seq=%s",
                    msg.get("code"), msg.get("field"), msg.get("seq"))
        self._complete(msg, {"ok": False, "error_code": msg.get("code"),
                             "field": msg.get("field")})
        self.state.update(last_seq=msg.get("seq", 0))

    def _on_wifi(self, msg):
        """Reader thread: the ESP's reply to get_wifi (issue #199 part 2).

        The reply has no id, so it completes the single get_wifi waiter, if
        one is registered and not yet answered. A reply with no waiter (for
        example after a timeout) is ignored. Only ssid, mode and ip are kept:
        the reply never carries a password, and nothing else is copied.
        """
        fields = {}
        for key in ("ssid", "mode", "ip"):
            value = msg.get(key)
            if not isinstance(value, str):
                return  # malformed: no waiter is completed
            fields[key] = value
        with self._ack_lock:
            waiter = self._wifi_waiter
            if waiter is not None and waiter["reply"] is None:
                waiter["reply"] = fields
                waiter["event"].set()

    def _on_hello(self, msg):
        """Handle the ESP's hello handshake (reader thread, issue #144, #200).

        The hello carries the firmware's protocol version. A mismatch, or a
        missing or non-integer proto, means the firmware and this bridge may
        disagree on what a command means, so motion is refused until matching
        firmware is flashed (fail closed; see _proto_denial_locked). The state
        is published so the Pi UI can show it. A later hello (after an ESP
        reboot) checks again.
        """
        proto = msg.get("proto")
        known = isinstance(proto, int) and not isinstance(proto, bool)
        ok = known and proto == EXPECTED_PROTO
        log.info("hello: proto=%s fw=%s", proto, msg.get("fw"))
        if not ok:
            log.error("protocol mismatch: ESP reports proto=%r (fw=%s), bridge expects "
                      "proto=%d — flash matching firmware; motion is refused until then",
                      proto, msg.get("fw"), EXPECTED_PROTO)
        with self._active_drive_lock:
            with self._mode_lock:
                self._proto = proto if known else None
                self._proto_ok = ok
            # A drive that was running before a mismatched hello must not
            # keep going: clear it and send one stop, under the same lock the
            # keep-alive uses. This runs BEFORE the state write, so a failing
            # state write (issue #212) cannot skip the stop.
            if not ok and self._active_drive is not None:
                self._active_drive = None
                try:
                    self._send_line({"cmd": "stop"})
                except Exception as e:
                    log.error("stop after proto mismatch failed: %s", e)
            # Issue #212: the state write must not kill the reader thread. An
            # error is logged and the reader keeps going.
            try:
                with self._mode_lock:
                    self.state.update(link_up=True, watchdog_fired=False,
                                      proto=self._proto, proto_ok=ok)
            except Exception as e:
                log.error("state write after hello failed: %s", e)

    def _on_state(self, msg):
        """Handle a periodic state broadcast from the ESP (reader thread)."""
        log.debug("state: speed=%s steer=%s pan=%s tilt=%s battery=%s "
                  "net_mode=%s net_ip=%s",
                  msg.get("speed"), msg.get("steer"),
                  msg.get("pan"), msg.get("tilt"), msg.get("battery"),
                  msg.get("net_mode"), msg.get("net_ip"))
        self.state.update(last_state=msg)

    # -- socket thread (CLI interface) ---------------------------------------

    def _create_socket(self):
        sock_path = self.cfg["socket_path"]
        d = os.path.dirname(sock_path)
        if d:
            os.makedirs(d, exist_ok=True)
        try:
            os.unlink(sock_path)
        except OSError:
            pass
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(sock_path)
        self._sock.listen(5)
        self._sock.settimeout(1.0)
        log.info("listening on %s", sock_path)

    def _socket_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn):
        try:
            conn.settimeout(SOCKET_TIMEOUT_S)
            data = b""
            # Total deadline across the whole read (issue #161 review): the
            # per-recv timeout alone does not stop a client that trickles one
            # byte just under the timeout, which would hold this handler thread
            # (and, if clients are served sequentially, every other client) open.
            deadline = time.monotonic() + SOCKET_TIMEOUT_S
            while b"\n" not in data:
                if time.monotonic() > deadline:
                    conn.sendall(b'{"error":"timeout"}\n')
                    return
                # Keep the in-flight recv from crossing the deadline: a client
                # trickling one byte just under the per-recv timeout would
                # otherwise hold the handler for an extra full recv timeout.
                conn.settimeout(max(0.05, deadline - time.monotonic()))
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
                if len(data) > SOCKET_LINE_MAX:
                    conn.sendall(b'{"error":"line too long"}\n')
                    return
            if not data:
                return
            try:
                cmd = json.loads(data.decode().strip())
            except json.JSONDecodeError:
                conn.sendall(b'{"error":"invalid json"}\n')
                return

            result = self._dispatch(cmd)
            conn.sendall((json.dumps(result) + "\n").encode())
        except socket.timeout:
            log.warning("socket client timed out")
        except Exception as e:
            log.error("socket handler error: %s", e)
        finally:
            conn.close()

    def _send_cmd(self, cmd_name, payload, src, last_command):
        """Send a firmware-acked camera command and wait for its own reply (issue #137).

        Issue #193: src must own the camera (camera mode). The check, the
        last_command update and the write run under _mode_lock, so a camera
        mode switch cannot land between them. A rejected command writes nothing
        and leaves last_command alone.

        The line carries a fresh integer "id"; only the ESP reply echoing that
        id can resolve the wait. The waiter is registered before the write, so
        an immediate reply is not lost, and it is removed on every exit path,
        so a late reply after a timeout is ignored.
        """
        with self._cmd_waiter(cmd_name) as (cid, waiter):
            with self._mode_lock:
                denial = self._mode_denial_locked("camera", src, cmd_name)
                if denial is None:
                    denial = self._proto_denial_locked(cmd_name)
                if denial is not None:
                    return denial
                self.state.update(last_command=last_command)
                sent = self._send_line(dict(payload, id=cid))
            return self._ack_result(cmd_name, sent, waiter)

    def _admin_cmd(self, c, cmd):
        """reboot (issue #56). Caller holds _mode_lock and has checked the
        source (issue #193).

        Not acked by the firmware: it keeps its fire-and-forget reply. reboot
        deliberately reboots the ESP. set_wifi and get_wifi have their own
        handlers (_set_wifi, _get_wifi).
        """
        # reboot
        # Issue #56: reboot the ESP on demand (a Pi-only agent can restart
        # the tank without power-cycling). Tolerate the expected link drop.
        self._send_line({"cmd": "reboot"})
        self.state.update(last_command={"cmd": "reboot"})
        return {"ok": True, "note": "ESP will reboot (link drops briefly)"}

    def _wifi_payload(self, cmd):
        """Build the set_wifi payload from a client command (issue #178).

        Returns (payload, None), or (None, reply) for input the bridge refuses
        before anything is sent. A reply names the field, never its value.
        """
        payload = {"cmd": "set_wifi"}
        if cmd.get("reset") is True:
            payload["reset"] = True
            return payload, None
        if not cmd.get("ssid"):
            return None, {"ok": False,
                          "error": "set_wifi requires a non-empty ssid (or reset:true)"}
        for field in ("ssid", "pass", "ip", "gateway"):
            value = cmd.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                return None, {"ok": False, "code": "range", "field": field,
                              "error": "set_wifi: %s must be a string" % field}
            problem = _wifi_text_problem(value)
            if problem is not None:
                return None, {"ok": False, "code": "range", "field": field,
                              "error": "set_wifi: %s %s" % (field, problem)}
            payload[field] = value
        return payload, None

    def _set_wifi(self, src, cmd):
        """set_wifi (issue #56, acked since issue #178): store the WiFi config
        on the ESP, id-correlated, like set_ota_auth.

        Gated like set_ota_auth: ui, or cli with maintenance mode on. The ESP
        acks after it has stored the config and before its delayed reboot, so
        the ack normally arrives before the link drops. A reject (missing,
        range, overflow) is ok:false with the ESP's code and field. The
        password is forwarded field by field and is never logged or echoed.
        The ack is awaited after _mode_lock is released (lock order, issue
        #193).
        """
        payload, refusal = self._wifi_payload(cmd)
        if refusal is not None:
            return refusal
        with self._cmd_waiter("set_wifi") as (cid, waiter):
            with self._mode_lock:
                if not (src == "ui" or (src == "cli" and self._maintenance)):
                    return self._reject(
                        "set_wifi is not allowed from src=%s (needs ui, or cli with maintenance mode on)"
                        % src)
                line = dict(payload, id=cid)
                if len(_wire_line(line)) > ESP_LINE_MAX:
                    # The firmware would answer overflow; refuse before sending.
                    return {"ok": False, "code": "overflow",
                            "error": "set_wifi: the line is over %d bytes after encoding "
                                     "(ssid/pass too long)" % ESP_LINE_MAX}
                sent = self._send_line(line)
                if sent:
                    self.state.update(last_command={"cmd": "set_wifi",
                                                    "reset": payload.get("reset", False)})
            result = self._ack_result("set_wifi", sent, waiter)
            with self._ack_lock:
                reply = waiter["reply"]
        if result.get("ok"):
            return {"ok": True, "note": "config stored — ESP will reboot to apply"}
        if reply is not None and reply.get("error_code") is not None:
            # The ESP's own rejection: pass its code and field on (no value).
            return {"ok": False, "error": result.get("error", "ESP rejected set_wifi"),
                    "code": reply.get("error_code"), "field": reply.get("field")}
        return result

    def _get_wifi(self, src):
        """get_wifi (issue #56, returned data since issue #199 part 2).

        Sends the query and waits (bounded by ack_timeout_ms) for the ESP's
        wifi reply, which the reader completes through _on_wifi(). The reply
        is {"ok": true, "ssid", "mode", "ip"} (no password). On a timeout or
        a dead link it is ok:false.

        Lock order: _wifi_query_lock is taken first and is never held by the
        reader. _mode_lock covers the gate and the write only; the wait for the
        reply holds no bridge lock.
        """
        with self._wifi_query_lock:
            waiter = {"cmd": "get_wifi", "event": threading.Event(), "reply": None}
            with self._ack_lock:
                self._wifi_waiter = waiter
            try:
                with self._mode_lock:
                    if not (src == "ui" or (src == "cli" and self._maintenance)):
                        return self._reject(
                            "get_wifi is not allowed from src=%s (needs ui, or cli with maintenance mode on)"
                            % src)
                    sent = self._send_line({"cmd": "get_wifi"})
                    if sent:
                        self.state.update(last_command={"cmd": "get_wifi"})
                if not sent:
                    return {"ok": False, "error": "serial link down — command not sent",
                            "code": "link_down"}
                timeout_s = max(0.0, int(self.cfg.get("ack_timeout_ms", 500))) / 1000.0
                waiter["event"].wait(timeout_s)
                with self._ack_lock:
                    reply = waiter["reply"]
            finally:
                with self._ack_lock:
                    self._wifi_waiter = None
        if reply is None:
            return {"ok": False,
                    "error": "no wifi reply from ESP within %d ms" % int(timeout_s * 1000),
                    "code": "timeout"}
        return dict(reply, ok=True)

    def _set_ota_auth(self, src, cmd):
        """set_ota_auth (issue #201): send the ESP its OTA login, id-correlated.

        Gated like set_wifi: ui, or cli with maintenance mode on. The user and
        password are forwarded field by field and are never logged or echoed:
        the reply is {"ok": true} or an error that names no value. The ack is
        awaited after _mode_lock is released (lock order, issue #193).
        """
        user = cmd.get("user")
        password = cmd.get("password")
        if not isinstance(user, str) or not isinstance(password, str):
            return {"ok": False, "error": "set_ota_auth requires string user and password"}
        # The ESP stores bytes as they arrive, so non-ASCII or control characters
        # would be stored mangled (json.dumps escapes them). Refuse them here.
        # The error names no value.
        if not (_printable_ascii(user) and _printable_ascii(password)):
            return {"ok": False,
                    "error": "set_ota_auth: user and password must be printable ASCII only (0x20-0x7e)"}
        payload = {"cmd": "set_ota_auth", "user": user, "password": password}
        with self._cmd_waiter("set_ota_auth") as (cid, waiter):
            with self._mode_lock:
                if not (src == "ui" or (src == "cli" and self._maintenance)):
                    return self._reject(
                        "set_ota_auth is not allowed from src=%s (needs ui, or cli with maintenance mode on)"
                        % src)
                sent = self._send_line(dict(payload, id=cid))
                if sent:
                    self.state.update(last_command={"cmd": "set_ota_auth"})
            result = self._ack_result("set_ota_auth", sent, waiter)
        if result.get("ok"):
            return {"ok": True}
        return result

    @contextlib.contextmanager
    def _cmd_waiter(self, cmd_name):
        """Register a waiter for one acked command and always remove it.

        Lets a caller send the line under its own lock (drive, issue #138)
        and wait for the ack after releasing it, while a write that raises
        still cannot leak the waiter into _pending.
        """
        cid, waiter = self._register(cmd_name)
        try:
            yield cid, waiter
        finally:
            with self._ack_lock:
                self._pending.pop(cid, None)

    def _ack_result(self, cmd_name, sent, waiter):
        """Build the dispatch result from the ESP's ack/error (issue #106).

        ``sent`` is the return of `_send_line()`: False means the serial
        handle was closed and the command was dropped — report ok:false
        immediately (no point waiting for an ack that can never arrive).
        Otherwise wait up to `ack_timeout_ms` for the reply to this command's
        id: an ack (ok) or an error (the ESP rejected the command, e.g.
        code=range). On timeout report ok:false so the caller knows the
        command was NOT confirmed.

        set_wifi and set_ota_auth come through here too (issue #178, #201).
        get_wifi has its own wait for the wifi line (_get_wifi, issue #199).
        reboot is not acked by the firmware and keeps its fire-and-forget reply.
        """
        if not sent:
            return {"ok": False, "error": "serial link down — command not sent",
                    "code": "link_down"}

        timeout_s = max(0.0, int(self.cfg.get("ack_timeout_ms", 500))) / 1000.0
        waiter["event"].wait(timeout_s)
        with self._ack_lock:
            reply = waiter["reply"]
        if reply is None:
            return {"ok": False,
                    "error": "no ack from ESP within %d ms"
                             % int(timeout_s * 1000),
                    "code": "timeout"}
        if reply["ok"]:
            return {"ok": True, "seq": reply["seq"]}
        return {"ok": False,
                "error": "ESP rejected %s: code=%s field=%s"
                         % (cmd_name, reply.get("error_code"), reply.get("field"))}

    def _dispatch(self, cmd):
        """Handle a CLI command and return a JSON-serialisable result.

        Issue #106: for the ESP-acked commands (drive/pan/tilt/pan-rel/
        tilt-rel/center/sweep/stop) the reply is only ok:true once the ESP
        has confirmed the command (ack) — a closed serial link or an ESP
        error (e.g. out-of-range) yields ok:false with an error.

        Issue #193: the src tag decides who may control. A rejected command
        replies ok:false with code "mode", writes nothing to the ESP and does
        not touch last_command.
        """
        c = cmd.get("cmd")
        # Issue #192: the src tag picks the speed profile and goes to the debug
        # log. It is never forwarded to the ESP (the payloads below are built
        # field by field).
        src, src_class = command_src(cmd)
        log.debug("cmd=%s src=%s class=%s", c, src, src_class)

        if c == "drive":
            speed = int(cmd.get("speed", 0))
            steer = int(cmd.get("steer", 0))
            # Speed profile per source class (issue #31, #192): clamp before
            # sending and before storing (so the keep-alive re-sends the
            # clamped values).
            speed, steer, clamped = self._clamp_drive(speed, steer, src_class)
            with self._cmd_waiter("drive") as (cid, waiter):
                # Issue #138: a zero drive (the brain's idle `drive 0 0`) is
                # sent once but must NOT become the active drive — otherwise
                # the keep-alive re-sends `drive 0 0` every 250 ms forever.
                # The state update and the send happen under
                # _active_drive_lock so _writer_loop can never re-send a stale
                # non-zero drive after this zero drive has been written. The
                # ack wait happens after the lock is released, so the
                # keep-alive is never blocked for up to ack_timeout_ms.
                with self._active_drive_lock:
                    # Issue #193: the owner check is in the same critical
                    # section as the store and the send, so a mode switch
                    # (which takes _active_drive_lock) cannot land in between.
                    with self._mode_lock:
                        denial = self._mode_denial_locked("drive", src, "drive")
                        # Issue #200: a zero drive is a stop and always goes
                        # through; only a motion drive is refused on a proto
                        # mismatch.
                        if denial is None and (speed or steer):
                            denial = self._proto_denial_locked("drive")
                    if denial is not None:
                        return denial
                    if speed == 0 and steer == 0:
                        self._active_drive = None
                    else:
                        self._active_drive = {"speed": speed, "steer": steer,
                                              "src": src, "class": src_class}
                    # Issue #98: a `drive` command is proof the client is
                    # alive — refresh the freshness timestamp (read by
                    # _writer_loop).
                    self._last_cmd_ms = int(time.time() * 1000)
                    sent = self._send_line({"cmd": "drive", "speed": speed,
                                            "steer": steer, "id": cid})
                self._last_send_ms = int(time.time() * 1000)
                # A fresh drive command means the client is (re-)engaged —
                # clear any prior command-timeout flag so state reflects
                # "alive" now.
                self.state.update(last_command={"cmd": "drive", "speed": speed, "steer": steer},
                                  command_timeout_fired=False)
                # Issue #106/#137: "ok" means the ESP executed the command. If
                # the serial handle was closed the line was dropped ->
                # ok:false; otherwise wait (bounded) for the reply to this id.
                result = self._ack_result("drive", sent, waiter)
            if clamped:
                result["clamped"] = clamped
            return result

        elif c == "pan":
            angle = int(cmd.get("angle", 90))
            return self._send_cmd("pan", {"cmd": "pan", "angle": angle}, src,
                                  {"cmd": "pan", "angle": angle})

        elif c == "tilt":
            angle = int(cmd.get("angle", 90))
            return self._send_cmd("tilt", {"cmd": "tilt", "angle": angle}, src,
                                  {"cmd": "tilt", "angle": angle})

        elif c == "pan-rel":
            delta = int(cmd.get("delta", 0))
            return self._send_cmd("pan-rel", {"cmd": "pan-rel", "delta": delta}, src,
                                  {"cmd": "pan-rel", "delta": delta})

        elif c == "tilt-rel":
            delta = int(cmd.get("delta", 0))
            return self._send_cmd("tilt-rel", {"cmd": "tilt-rel", "delta": delta}, src,
                                  {"cmd": "tilt-rel", "delta": delta})

        elif c == "center":
            return self._send_cmd("center", {"cmd": "center"}, src, {"cmd": "center"})

        elif c == "sweep":
            axis = cmd.get("axis", "pan")
            if axis not in ("pan", "tilt"):
                return {"error": f"invalid axis: {axis} (must be pan|tilt)"}
            try:
                frm = int(cmd.get("from"))
                to = int(cmd.get("to"))
                steps = int(cmd.get("steps"))
            except (TypeError, ValueError):
                return {"error": "sweep requires integer from/to/steps"}
            if not (0 <= frm <= 180 and 0 <= to <= 180):
                return {"error": "sweep from/to must be in [0, 180]"}
            if not (1 <= steps <= 50):
                return {"error": "sweep steps must be in [1, 50]"}
            return self._send_cmd(
                "sweep", {"cmd": "sweep", "axis": axis, "from": frm, "to": to, "steps": steps},
                src,
                {"cmd": "sweep", "axis": axis, "from": frm, "to": to, "steps": steps})

        elif c == "stop":
            # Issue #193: three cases under _active_drive_lock.
            #   * the kill switch: drive mode is ai and src is ui, or cli with
            #     maintenance on. Drive mode goes to human, the active drive is
            #     cleared, stop is written.
            #   * any other source that owns drive (ai sources in ai mode;
            #     ui, or cli with maintenance, in human mode): accepted as before.
            #   * everyone else (AI sources in human mode, cli without
            #     maintenance, cli in ai mode): rejected.
            kill = False
            sent = None
            with self._cmd_waiter("stop") as (cid, waiter):
                try:
                    with self._active_drive_lock:
                        with self._mode_lock:
                            kill = self._control["drive"] == "ai" and (
                                src == "ui" or (src == "cli" and self._maintenance))
                            denial = (None if kill
                                      else self._mode_denial_locked("drive", src, "stop"))
                        if denial is not None:
                            return denial
                        if kill:
                            self._control["drive"] = "human"
                        self._active_drive = None
                        sent = self._send_line({"cmd": "stop", "id": cid})
                finally:
                    # The mode may already have changed when the write raised:
                    # state.json must match the in-memory mode in every case.
                    if kill:
                        self._publish_control()
                result = self._ack_result("stop", sent, waiter)
            # An explicit stop means the client is engaged — clear any prior
            # command-timeout flag so state reflects "client present" now.
            self.state.update(last_command={"cmd": "stop"}, command_timeout_fired=False)
            if kill:
                # Reply carries the new control state even if the ESP ack
                # failed: the drive mode has already changed.
                log.warning("kill switch: src=%s stopped the tank; drive mode is now human", src)
                result["control"] = self._publish_control()
            return result

        elif c == "state":
            return self.state.read()

        elif c == "watchdog-test":
            # Stop the keep-alive only (issue #163: do NOT send stop - a stop
            # disarms the ESP watchdog). If the tank is moving, the ESP
            # watchdog fires within SERIAL_WATCHDOG_MS.
            # Issue #193: only cli with maintenance mode on may run it.
            with self._active_drive_lock:
                with self._mode_lock:
                    if not (src == "cli" and self._maintenance):
                        return self._reject(
                            "watchdog-test needs src=cli with maintenance mode on (src=%s)" % src)
                self._active_drive = None
            return {"ok": True, "note": "keep-alive disabled — the ESP watchdog fires within SERIAL_WATCHDOG_MS only if the last drive was non-zero (start a slow drive first)"}

        elif c == "set_wifi":
            # Issue #178: acked by the ESP. The same gate as the other admin
            # commands (checked inside _set_wifi, under _mode_lock).
            return self._set_wifi(src, cmd)

        elif c == "get_wifi":
            # Issue #199 (part 2): returns the ESP's wifi reply. Same gate as the
            # other admin commands (checked inside _get_wifi, under _mode_lock).
            return self._get_wifi(src)

        elif c == "set_ota_auth":
            # Issue #201: the same gate as the other admin commands (checked
            # inside _set_ota_auth, under _mode_lock).
            return self._set_ota_auth(src, cmd)

        elif c in ADMIN_CMDS:
            # Issue #56 commands, gated by issue #193: ui, or cli with
            # maintenance mode on. Never AI sources.
            with self._mode_lock:
                if not (src == "ui" or (src == "cli" and self._maintenance)):
                    return self._reject(
                        "%s is not allowed from src=%s (needs ui, or cli with maintenance mode on)"
                        % (c, src))
                return self._admin_cmd(c, cmd)

        elif c == "control":
            # Issue #193: switch drive and/or camera mode. Only the UI. A drive
            # mode change stops the motors and clears the active drive.
            if src != "ui":
                return self._reject("control is only accepted from src=ui (src=%s)" % src)
            new = {}
            for role in ("drive", "camera"):
                if role in cmd:
                    if cmd[role] not in CONTROL_MODES:
                        return {"ok": False,
                                "error": "control %s must be ai or human" % role}
                    new[role] = cmd[role]
            if "camera" in new:
                with self._mode_lock:
                    self._control["camera"] = new["camera"]
            new_drive = new.get("drive")

            def change_drive():
                if new_drive is None or new_drive == self._control["drive"]:
                    return False
                self._control["drive"] = new_drive
                return True

            ack = self._stop_for_mode_change(change_drive)
            result = ack if ack is not None else {"ok": True}
            result["control"] = self._publish_control()
            return result

        elif c == "maintenance":
            # Issue #193: the maintenance toggle (cli counts as human while on).
            # Turning it off while cli is the drive owner stops the tank.
            if src != "ui":
                return self._reject("maintenance is only accepted from src=ui (src=%s)" % src)
            enabled = cmd.get("enabled")
            if not isinstance(enabled, bool):
                return {"ok": False, "error": "maintenance requires enabled: true or false"}

            def change_maintenance():
                with self._mode_lock:
                    self._maintenance = enabled
                driver = self._active_drive
                return (not enabled) and bool(driver) and driver.get("src") == "cli"

            ack = self._stop_for_mode_change(change_maintenance)
            result = ack if ack is not None else {"ok": True}
            result["maintenance"] = enabled
            self._publish_control()
            return result

        else:
            return {"error": f"unknown command: {c}"}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Tankie serial bridge daemon")
    ap.add_argument("--config", default=None, help="path to config.yaml")
    ap.add_argument("--daemon", action="store_true", help="fork into background")
    args = ap.parse_args()

    # Resolve config path: --config wins, then the installed system config
    # (/etc/tankie/serial_bridge.yaml, installed by setup.sh), then the checkout-relative
    # conf/ (dev execution from the repo), then built-in defaults.
    cfg_path = args.config
    if cfg_path is None:
        here = os.path.dirname(os.path.abspath(__file__))
        candidate = os.path.join(here, "..", "conf", "serial_bridge.yaml")
        if not os.path.exists(candidate):
            candidate = "/etc/tankie/serial_bridge.yaml"
        if os.path.exists(candidate):
            cfg_path = candidate

    cfg = load_config(cfg_path)

    # Logging
    level = getattr(logging, cfg.get("log_level", "INFO").upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    if args.daemon and os.getpid() != 1:
        # Double-fork daemonise (simple version)
        if os.fork() > 0:
            sys.exit(0)
        os.setsid()
        if os.fork() > 0:
            sys.exit(0)
        # Redirect stdio to /dev/null
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)

    bridge = Bridge(cfg)

    # Issue #194: systemd stops the unit with SIGTERM. Turn the first one into
    # a normal exit so stop() runs (STOPPING=1, stop line to the ESP, socket
    # unlink). The handler is set before start(), so a SIGTERM during start-up
    # also takes this path. Further SIGTERMs are ignored (SIG_IGN), so one
    # arriving during stop() cannot abort the cleanup. If stop() hangs anyway,
    # systemd's SIGKILL after TimeoutStopSec is the backstop.
    def _on_sigterm(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _on_sigterm)

    # Run until interrupted
    try:
        bridge.start()
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()


if __name__ == "__main__":
    main()
