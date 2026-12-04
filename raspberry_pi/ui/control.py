"""Control tab logic: driver, camera operator, keep-alive, heartbeat, STOP (issue #198).

One :class:`ControlHub` is shared by every ``/ws/control`` connection. It holds
the state that matters for safety: which connection is the **driver**, which is
the **camera operator**, the last drive the driver sent, and whether a STOP has
latched.

Drive roles (decisions in #187):

* A connection becomes the driver when it switches drive from ``ai`` to
  ``human``, when it takes over (``take_over``), or when it sends a ``drive``
  while drive is ``human`` and nobody is driving. The last rule is off after a
  driver is lost or a kill switch fired (``needs_takeover``): then only
  ``take_over`` reclaims the stick, so a silent tab cannot grab it back.
* Only the driver's ``drive`` reaches the bridge.

Camera roles (independent of drive, #187):

* A connection becomes the camera operator when it switches camera from ``ai``
  to ``human``, when it takes over the camera (``take_over_camera``), or when it
  sends ``pan``/``tilt``/``center`` while camera is ``human`` and nobody holds
  the role. Losing it (disconnect or heartbeat timeout) only frees the role: no
  stop, no mode change.
* Only the camera operator's ``pan``/``tilt``/``center`` reach the bridge, and
  only while camera mode is ``human``. The camera operator may differ from the
  driver.

Other connections are watchers. ``stop`` is accepted from any connection. A
watcher may also send ``control``, ``maintenance`` and ``task``. Every bridge
command carries ``src: ui``.

STOP ordering: the stop latch is set first (synchronously). Motion writes
(drive, keep-alive, stop) go through one ``asyncio.Lock``, and the latch is
checked again under that lock. So a drive already holding the lock finishes
first, the stop follows, and no drive-like write can come after it while the
latch is set.

Liveness (driven by :meth:`ControlHub.tick`, called every ``tick_s``):

* the driver's joystick is re-sent every ``keepalive_s`` while deflected
  (the bridge's human drive timeout is 500 ms);
* the driver is lost if it sends nothing (no message, no heartbeat) for
  ``heartbeat_timeout_s``, or its socket closes. Losing the driver sends ``stop``
  at once. Then drive stays ``human`` (``stay_human``) or goes to ``ai``
  (``switch_to_ai``, sent after the stop);
* the camera operator is freed in the same way, with no bridge command.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from .bridge_client import BridgeUnavailable
from .brain_state import BrainStateReader, unconfigured

try:  # the brain package is installed next to the UI, but may be absent
    from brain.task_file import read_task_file, write_task_file
except ImportError:  # pragma: no cover - exercised by a subprocess test
    read_task_file = None  # type: ignore[assignment]
    write_task_file = None  # type: ignore[assignment]

__all__ = ["ControlHub", "ControlTiming", "Client", "MAX_MESSAGE_CHARS", "MAX_TASK_CHARS"]

log = logging.getLogger("ui.control")

MAX_MESSAGE_CHARS = 4096
MAX_TASK_CHARS = 2000
DRIVE_LIMIT = 255
ANGLE_MIN, ANGLE_MAX = 0, 180
_MODES = ("ai", "human")
_ZERO = (0, 0)


@dataclass(frozen=True)
class ControlTiming:
    """Intervals, in seconds. Production values; tests inject smaller ones."""

    tick_s: float = 0.1            # how often each connection runs tick()
    keepalive_s: float = 0.2       # re-send the held drive at least this often
    heartbeat_timeout_s: float = 1.0
    state_poll_s: float = 0.5      # bridge state cache lifetime / push period
    # The keep-alive re-sends a held drive only while the driver's own drive
    # messages are this fresh. A heartbeat alone never keeps motion going.
    drive_fresh_s: float = 0.3


class _BadRequest(Exception):
    """Client sent something invalid. ``str(exc)`` is safe to show."""


@dataclass(eq=False)
class Client:
    """One ``/ws/control`` connection."""

    id: int
    last_seen: float


BridgeSend = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


class ControlHub:
    def __init__(
        self,
        *,
        send: BridgeSend,
        task_file: str,
        on_driver_disconnect: str,
        timing: ControlTiming = ControlTiming(),
        clock: Callable[[], float] = time.monotonic,
        brain_state_file: Optional[str] = None,
    ) -> None:
        self._send = send
        self._task_file = task_file
        # #210: the brain's live state (cached 0.5 s). None = not configured.
        self._brain = BrainStateReader(brain_state_file) if brain_state_file else None
        self._on_disconnect = on_driver_disconnect
        self._t = timing
        self._clock = clock

        self._next_id = 0
        self._clients: Dict[int, Client] = {}
        self._driver: Optional[Client] = None
        self._needs_takeover = False
        self._camera_operator: Optional[Client] = None
        self._stop_latched = False
        self._drive: Tuple[int, int] = _ZERO
        self._last_drive_sent = 0.0
        self._last_drive_msg = -1e9   # last drive message from the driver
        self._tasks: set = set()      # hub-owned background work (driver loss)

        # Bridge state cache: (monotonic time, state dict or None, error or None).
        self._cache: Tuple[float, Optional[Dict[str, Any]], Optional[str]] = (-1e9, None, "not polled yet")
        self._poll_lock = asyncio.Lock()
        # Orders every motion write (drive, keep-alive, stop) and mode changes.
        self._motion_lock = asyncio.Lock()

    # -- connections ---------------------------------------------------------

    def connect(self) -> Client:
        self._next_id += 1
        client = Client(id=self._next_id, last_seen=self._clock())
        self._clients[client.id] = client
        return client

    async def disconnect(self, client: Client) -> None:
        self._clients.pop(client.id, None)
        if self._camera_operator is client:
            self._free_camera("disconnect")
        self._lose_driver(client, "disconnect")

    @property
    def timing(self) -> ControlTiming:
        return self._t

    # -- bridge plumbing -----------------------------------------------------

    async def _bridge(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Send one ordered command (mode changes, maintenance). Raises :class:`BridgeUnavailable`."""
        async with self._motion_lock:
            return await self._send(dict(cmd, src="ui"))

    async def _send_drive(self, speed: int, steer: int) -> Optional[Dict[str, Any]]:
        """Send a drive under the motion lock. Returns None if a stop latched first."""
        async with self._motion_lock:
            if self._stop_latched and (speed or steer):
                return None
            return await self._send({"cmd": "drive", "speed": speed, "steer": steer, "src": "ui"})

    async def _send_stop(self) -> Dict[str, Any]:
        """Latch first, then send ``stop`` after any drive already in flight."""
        self._stop_latched = True
        self._drive = _ZERO
        async with self._motion_lock:
            return await self._send({"cmd": "stop", "src": "ui"})

    async def _poll_bridge(self, force: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        async with self._poll_lock:
            at, state, err = self._cache
            if not force and self._clock() - at < self._t.state_poll_s:
                return state, err
            try:
                state = await self._send({"cmd": "state", "src": "ui"})
                if state.get("ok") is False:
                    raise BridgeUnavailable(str(state.get("error", "bridge refused state")))
                self._cache = (self._clock(), state, None)
            except BridgeUnavailable as exc:
                log.warning("bridge state unavailable: %s", exc)
                self._cache = (self._clock(), None, str(exc))
            return self._cache[1], self._cache[2]

    def _invalidate_cache(self) -> None:
        self._cache = (-1e9, self._cache[1], self._cache[2])

    def _remember_control(self, reply: Dict[str, Any]) -> None:
        """Keep the cache in step with a reply that carries the new control."""
        control = reply.get("control")
        if not isinstance(control, dict):
            return
        at, state, err = self._cache
        if state is not None:
            state = dict(state, control=dict(control))
            self._cache = (at, state, err)

    async def _mode(self, role: str, *, force: bool = False) -> Optional[str]:
        """Current mode of ``role`` ("drive"/"camera") from the bridge, or None if unknown."""
        state, _ = await self._poll_bridge(force=force)
        if not state:
            return None
        return (state.get("control") or {}).get(role)

    # -- message handling ----------------------------------------------------

    async def handle(self, client: Client, raw: str) -> List[Dict[str, Any]]:
        """Handle one text frame. Returns the messages to send back to ``client``.

        Never raises for bad input or bridge failures; those become ``error``
        messages. Drive and heartbeat messages get no snapshot (they are high
        rate); every other message is followed by a fresh snapshot.
        """
        client.last_seen = self._clock()
        try:
            msg = self._parse(raw)
            kind = msg["type"]
            if kind == "hb":
                return []
            out = await self._dispatch(client, kind, msg)
        except _BadRequest as exc:
            return [{"type": "error", "code": "bad_request", "error": str(exc)}]
        except BridgeUnavailable as exc:
            return [{"type": "error", "code": "bridge", "error": str(exc)}]
        except Exception:  # noqa: BLE001 - one bad message must not drop the socket
            log.exception("control: unexpected error handling a message")
            return [{"type": "error", "code": "internal", "error": "internal error"}]
        if msg["type"] in ("drive", "hb"):
            return out
        return out + [await self.snapshot(client)]

    def _parse(self, raw: str) -> Dict[str, Any]:
        if len(raw) > MAX_MESSAGE_CHARS:
            raise _BadRequest("message too large")
        try:
            msg = json.loads(raw)
        except ValueError as exc:
            raise _BadRequest("message is not valid JSON") from exc
        if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
            raise _BadRequest("message must be an object with a string 'type'")
        return msg

    async def _dispatch(self, client: Client, kind: str, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        if kind == "drive":
            return await self._on_drive(client, msg)
        if kind in ("pan", "tilt"):
            angle = _int_field(msg, "angle", ANGLE_MIN, ANGLE_MAX)
            return await self._camera(client, {"cmd": kind, "angle": angle})
        if kind == "center":
            return await self._camera(client, {"cmd": "center"})
        if kind == "stop":
            return await self._stop()
        if kind == "take_over":
            return await self._take_over(client)
        if kind == "take_over_camera":
            return await self._take_over_camera(client)
        if kind == "control":
            return await self._control(client, msg)
        if kind == "maintenance":
            enabled = msg.get("enabled")
            if not isinstance(enabled, bool):
                raise _BadRequest("maintenance needs enabled: true or false")
            reply = await self._bridge({"cmd": "maintenance", "enabled": enabled})
            return [self._bridge_reply("maintenance", reply)]
        if kind == "task":
            return [await self._task(msg)]
        raise _BadRequest(f"unknown message type: {kind}")

    # -- drive ----------------------------------------------------------------

    async def _on_drive(self, client: Client, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        speed = _int_field(msg, "speed", -DRIVE_LIMIT, DRIVE_LIMIT)
        steer = _int_field(msg, "steer", -DRIVE_LIMIT, DRIVE_LIMIT)
        neutral = (speed == 0 and steer == 0)

        if self._driver is not client:
            if self._driver is None and not self._needs_takeover and not neutral \
                    and await self._mode("drive") == "human":
                self._claim(client)
            else:
                return [_error("not_driver", "you are watching: take over to drive")]

        self._last_drive_msg = self._clock()
        if neutral:
            # Release: forward once (the bridge needs the zero) and re-arm the latch.
            # The zero is set before the send, so it holds even if the bridge is down.
            self._stop_latched = False
            self._drive = _ZERO
            reply = await self._send_drive(0, 0)
            return _maybe_error("drive", reply or {"ok": True})

        if self._stop_latched:
            return [_error("stopped", "stopped: release the stick before driving again")]

        self._drive = (speed, steer)
        self._last_drive_sent = self._clock()
        try:
            reply = await self._send_drive(speed, steer)
        except BridgeUnavailable:
            # Fresh stick input is needed after an outage: never resend this drive.
            self._drive = _ZERO
            raise
        if reply is None:
            return [_error("stopped", "stopped: release the stick before driving again")]
        return _maybe_error("drive", reply)

    def _claim(self, client: Client) -> None:
        self._driver = client
        self._needs_takeover = False
        self._stop_latched = False
        self._drive = _ZERO
        log.info("control: connection %d is now the driver", client.id)

    # -- camera ---------------------------------------------------------------

    async def _camera(self, client: Client, cmd: Dict[str, Any]) -> List[Dict[str, Any]]:
        state, err = await self._poll_bridge()
        if state is None:
            raise BridgeUnavailable(err or "bridge state unavailable")
        if (state.get("control") or {}).get("camera") != "human":
            return [_error("mode", "camera is in ai mode: switch camera to human first")]
        if self._camera_operator is None:
            self._claim_camera(client)
        elif self._camera_operator is not client:
            return [_error("not_camera_operator", "you are watching the camera: take over to aim it")]
        reply = await self._bridge(cmd)
        return _maybe_error(cmd["cmd"], reply)

    def _claim_camera(self, client: Client) -> None:
        self._camera_operator = client
        log.info("control: connection %d is now the camera operator", client.id)

    def _free_camera(self, reason: str) -> None:
        self._camera_operator = None
        log.info("control: camera operator freed (%s); no bridge command sent", reason)

    async def _take_over_camera(self, client: Client) -> List[Dict[str, Any]]:
        state, err = await self._poll_bridge(force=True)
        if state is None:
            raise BridgeUnavailable(err or "bridge state unavailable")
        if (state.get("control") or {}).get("camera") != "human":
            return [_error("mode", "camera is in ai mode: switch camera to human first")]
        if self._camera_operator is not client:
            self._claim_camera(client)
        return [{"type": "ok", "cmd": "take_over_camera"}]

    # -- take over / stop / mode ----------------------------------------------

    async def _take_over(self, client: Client) -> List[Dict[str, Any]]:
        state, err = await self._poll_bridge(force=True)
        if state is None:
            raise BridgeUnavailable(err or "bridge state unavailable")
        if (state.get("control") or {}).get("drive") != "human":
            return [_error("mode", "drive is in ai mode: switch drive to human first")]
        if self._driver is client:
            return [{"type": "ok", "cmd": "take_over"}]
        # Stop first so the previous driver's motion ends before the new one starts.
        stop_reply = await self._send_stop()
        self._claim(client)
        return [self._bridge_reply("stop", stop_reply, cmd_name="take_over")]

    async def _stop(self) -> List[Dict[str, Any]]:
        reply = await self._send_stop()
        # The bridge only adds "control" to a stop reply when this stop was the
        # kill switch (ai mode -> human). Nobody is driving then.
        if isinstance(reply.get("control"), dict):
            self._needs_takeover = True
            log.warning("control: kill switch fired; drive is human")
        self._remember_control(reply)
        self._invalidate_cache()  # re-read on next snapshot
        return [self._bridge_reply("stop", reply)]

    async def _control(self, client: Client, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        cmd: Dict[str, Any] = {"cmd": "control"}
        for role in ("drive", "camera"):
            if role in msg:
                if msg[role] not in _MODES:
                    raise _BadRequest(f"{role} must be ai or human")
                cmd[role] = msg[role]
        if len(cmd) == 1:
            raise _BadRequest("control needs drive and/or camera")

        state, err = await self._poll_bridge(force=True)
        if state is None:
            raise BridgeUnavailable(err or "bridge state unavailable")
        before = state.get("control") or {}
        reply = await self._bridge(cmd)
        if reply.get("ok") is False:
            return [self._bridge_reply("control", reply)]
        self._remember_control(reply)

        new_drive = cmd.get("drive")
        if new_drive == "human" and before.get("drive") == "ai" and self._driver is None:
            self._claim(client)
            self._needs_takeover = False
        elif new_drive == "ai":
            self._driver = None
            self._needs_takeover = False
            self._stop_latched = False
            self._drive = _ZERO

        new_camera = cmd.get("camera")
        if new_camera == "human" and before.get("camera") == "ai" and self._camera_operator is None:
            self._claim_camera(client)
        elif new_camera == "ai":
            self._camera_operator = None
        return [self._bridge_reply("control", reply)]

    # -- task -----------------------------------------------------------------

    async def _task(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        raw = msg.get("task")
        if raw is None:
            task = None
        elif isinstance(raw, str):
            if len(raw) > MAX_TASK_CHARS:
                raise _BadRequest(f"task must be at most {MAX_TASK_CHARS} characters")
            task = raw.strip() or None
            if task is None:
                raise _BadRequest("task is empty; send null to clear it")
        else:
            raise _BadRequest("task must be a string, or null to clear")
        if write_task_file is None:
            return _error("unavailable", "the brain package is not installed: task entry is unavailable")
        ok = await asyncio.to_thread(write_task_file, self._task_file, task)
        if not ok:
            return _error("task_file", "could not write the task file")
        return {"type": "ok", "cmd": "task", "task": task}

    # -- driver loss, keep-alive, heartbeat ------------------------------------

    def _lose_driver(self, client: Client, reason: str) -> None:
        """Drop the driver role now; the stop runs in a hub-owned task.

        The task that noticed the loss (often another connection's tick, or this
        connection's own handler) may be cancelled mid-way. The stop and the
        switch_to_ai step must not depend on it, so they are not awaited here.
        """
        if self._driver is not client:
            return
        self._driver = None
        self._drive = _ZERO
        self._needs_takeover = True
        log.warning("control: driver lost (%s)", reason)
        task = asyncio.get_running_loop().create_task(self._driver_loss_steps(reason))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _driver_loss_steps(self, reason: str) -> None:
        try:
            await self._send_stop()
        except BridgeUnavailable as exc:
            log.error("control: driver lost (%s) and the stop failed: %s", reason, exc)
        log.warning("control: stop sent after the driver was lost (%s)", reason)
        self._invalidate_cache()
        if self._on_disconnect == "switch_to_ai":
            try:
                # Checked under the motion lock, so a driver that claimed the
                # role while the stop was in flight is not handed over.
                async with self._motion_lock:
                    if self._driver is not None:
                        log.info("control: driver role was claimed meanwhile; drive stays as it is")
                        return
                    await self._send(dict({"cmd": "control", "drive": "ai"}, src="ui"))
                self._needs_takeover = False
                log.warning("control: drive handed to ai after the driver was lost")
            except BridgeUnavailable as exc:
                log.error("control: could not switch drive to ai: %s", exc)

    def configure(self, *, on_driver_disconnect: str) -> None:
        """Apply a new ``on_driver_disconnect`` to later disconnects (config tab, #199)."""
        if on_driver_disconnect not in ("stay_human", "switch_to_ai"):
            raise ValueError(f"unknown on_driver_disconnect {on_driver_disconnect!r}")
        self._on_disconnect = on_driver_disconnect

    async def shutdown(self, timeout_s: float = 5.0) -> None:
        """Let hub-owned tasks (driver-loss stops) finish, then cancel the rest.

        Called from the app's lifespan on exit. A stop that is already in flight
        gets up to ``timeout_s`` to complete; anything still pending after that
        is cancelled, so no task is left behind when the loop closes.
        """
        pending = set(self._tasks)
        if pending:
            log.info("control: waiting for %d driver-loss task(s) at shutdown", len(pending))
            await asyncio.wait(pending, timeout=timeout_s)
        leftover = [task for task in self._tasks if not task.done()]
        for task in leftover:
            task.cancel()
        if leftover:
            log.warning("control: cancelled %d driver-loss task(s) at shutdown", len(leftover))
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def tick(self) -> None:
        """Run the liveness checks. Safe to call from every connection's loop."""
        now = self._clock()
        operator = self._camera_operator
        if operator is not None and now - operator.last_seen > self._t.heartbeat_timeout_s:
            if self._camera_operator is operator:
                self._free_camera("silent")
        driver = self._driver
        if driver is None:
            return
        if now - driver.last_seen > self._t.heartbeat_timeout_s:
            self._lose_driver(driver, "silent")
            return
        if self._drive != _ZERO and not self._stop_latched and self._driver is driver:
            if now - self._last_drive_msg > self._t.drive_fresh_s:
                # No fresh stick input (heartbeats only): stop re-sending the drive.
                self._drive = _ZERO
            elif now - self._last_drive_sent >= self._t.keepalive_s:
                self._last_drive_sent = now
                speed, steer = self._drive
                try:
                    await self._send_drive(speed, steer)
                except BridgeUnavailable as exc:
                    # Stop re-sending after a failed write: fresh input is needed.
                    self._drive = _ZERO
                    log.warning("control: keep-alive drive failed: %s", exc)

    # -- snapshot -------------------------------------------------------------

    async def snapshot(self, client: Client) -> Dict[str, Any]:
        """The state push for ``client``: bridge state, brain state, both roles.

        ``brain`` holds the task (from the task file) and the brain's live state
        (#210): ``stale`` is true when the brain is not running (its file is
        missing, old or malformed), and then ``state`` is None.
        """
        state, err = await self._poll_bridge()
        task = await asyncio.to_thread(_read_task, self._task_file)
        live = await asyncio.to_thread(self._brain.read) if self._brain is not None \
            else unconfigured()
        driver = _holder(self._driver, client)
        camera = _holder(self._camera_operator, client)
        return {
            "type": "state",
            "role": "driver" if driver == "you" else "watcher",
            "driver": driver,
            "needs_takeover": self._needs_takeover,
            "stop_latched": self._stop_latched,
            "camera_role": "operator" if camera == "you" else "watcher",
            "camera_operator": camera,
            "bridge": state,
            "bridge_error": err,
            "brain": {"task": task, **live},
        }

    def _bridge_reply(self, what: str, reply: Dict[str, Any], cmd_name: Optional[str] = None) -> Dict[str, Any]:
        if reply.get("ok") is False:
            return {"type": "error", "code": "rejected", "cmd": cmd_name or what,
                    "error": str(reply.get("error", "rejected by the bridge"))}
        return {"type": "ok", "cmd": cmd_name or what}


# -- helpers ----------------------------------------------------------------

def _holder(holder: Optional[Client], client: Client) -> str:
    if holder is None:
        return "none"
    return "you" if holder is client else "other"


def _int_field(msg: Dict[str, Any], key: str, lo: int, hi: int) -> int:
    value = msg.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _BadRequest(f"{key} must be an integer")
    if not lo <= value <= hi:
        raise _BadRequest(f"{key} must be between {lo} and {hi}")
    return value


def _error(code: str, text: str) -> Dict[str, Any]:
    return {"type": "error", "code": code, "error": text}


def _maybe_error(cmd_name: str, reply: Dict[str, Any]) -> List[Dict[str, Any]]:
    if reply.get("ok") is False:
        return [{"type": "error", "code": "rejected", "cmd": cmd_name,
                 "error": str(reply.get("error", "rejected by the bridge"))}]
    return []


def _read_task(path: str) -> Optional[str]:
    if read_task_file is None:
        return None
    return read_task_file(path)
