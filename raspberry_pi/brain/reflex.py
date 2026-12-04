"""Reflex System 1 — the safety net (issue #80, Phase 2 T4).

The reflex loop **owns stop** (invariant 2): every tick it maps the latest
frame + detections + the deliberation loop's pending action into one safe
drive command, and it is the **sole writer** of drive commands to the bridge
(invariant 1). The deliberation loop (T5) only *proposes* via a
thread-safe pending-action slot; the reflex loop decides.

Two pieces:

* :class:`ReflexController` — a **pure** decision function (no I/O, no
  threads, no config-file reads). All parameters are explicit so the full
  test matrix runs in milliseconds.
* :class:`ReflexLoop` — a daemon thread running ``grab -> detect -> decide ->
  bridge`` at ``reflex_hz`` (D3: 10 Hz). ``start()``/``stop()`` are
  idempotent; ``stop()`` sends one final ``drive 0 0`` before exiting.

Safety invariants enforced here:
  * **Invariant 2** — the reflex loop can always pre-empt the VLM: a
    center-lane obstacle always yields ``drive 0 0`` regardless of any
    pending action.
  * **Invariant 4** — LocalAI unreachable / no frame / detect() failed
    => ``drive 0 0`` (a dead perception stack is a stop, never a free drive).
  * **A2 (#80)** — detection-only obstacle avoidance is implemented but
    **disabled by default** (``reflex_obstacle_enabled: false``) until depth
    (T15) lands; the switch is config-driven for testing.
  * **A4 (#80)** — idle keep-alive: with nothing to do, every tick sends
    ``drive 0 0`` (a stale drive command can't persist).
  * **Pending TTL (#140)** — a pending ``drive`` older than ``pending_ttl_s``
    (measured from the slot's ``set()``) is expired: the slot is cleared once
    and the tick idles (``drive 0 0``). Pan/tilt are one-shot and not subject
    to it. A camera dropout (no frame) also clears the slot, so a drive from
    before the outage never resumes when frames return.
  * **Control modes (#195)** — while the bridge's drive mode is not ``ai``
    (``human``, or unknown because the bridge can't be read), the loop sends
    nothing: no drive, no idle stop, no pan/tilt. It also clears the pending
    action. While the camera mode is not ``ai``, pan/tilt are dropped and
    the drive still runs.

Steer sign convention (tankie/wheels.h, issue #85):
  ``steer > 0 = turn RIGHT``, ``steer < 0 = turn LEFT``. Therefore an
  obstacle on the **left** of the lane is avoided by steering **right**
  (``+steer_around``), and one on the **right** by steering **left**
  (``-steer_around``) — away from the obstacle, never into it.

No IP addresses or model names in this module (A4); the LocalAI client and
the bridge client are injected.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from .control_modes import parse_control_state
from .schemas import ReflexResult

__all__ = ["ReflexController", "ReflexLoop", "frame_to_b64", "DEFAULT_PENDING_TTL_S"]

# The idle keep-alive command (A4): sent every tick when there is nothing to
# do, so a stale drive command on the bridge/ESP can never persist.
IDLE_CMD = {"cmd": "drive", "speed": 0, "steer": 0}

logger = logging.getLogger("brain.reflex")

# issue #140: default TTL for a pending drive (matches BrainConfig.pending_drive_ttl_s).
DEFAULT_PENDING_TTL_S = 2.0

# issue #140: minimum seconds between two "expired" log lines.
_EXPIRY_LOG_EVERY_S = 5.0


def frame_to_b64(frame: Any) -> Optional[str]:
    """Encode a grabbed frame as a JPEG base64 string for ``detect()``.

    Accepts ``bytes``/``bytearray`` (already-encoded), a ``cv2``-decodable
    image (``numpy`` array), or anything exposing ``tobytes()``. Returns
    ``None`` when the frame cannot be encoded (the loop treats that as
    "no frame" and stops — invariant 4). Never raises.
    """
    if frame is None:
        return None
    try:
        if isinstance(frame, (bytes, bytearray)):
            raw = bytes(frame)
        else:
            try:
                import cv2  # lazy: keeps the module importable without cv2

                ok, buf = cv2.imencode(".jpg", frame)
                if not ok:
                    return None
                raw = buf.tobytes()
            except ImportError:
                # No cv2: fall back to raw bytes (tests use this path). These
                # are NOT JPEG, so the image/jpeg label only holds with cv2.
                raw = frame.tobytes() if hasattr(frame, "tobytes") else bytes(frame)
        return base64.b64encode(raw).decode("ascii")
    except Exception:
        return None


class ReflexController:
    """Pure decision function: detections + pending action -> drive command.

    No I/O, no threads, no config file reads — all parameters are explicit
    so the full test matrix can run in milliseconds.

    Parameters
    ----------
    enabled:
        A2 (#80): when ``False`` (the default until depth lands, T15),
        detections are ignored entirely — the controller only passes the
        pending action through (or idles). ``True`` = detection-only
        obstacle avoidance.
    block_classes:
        A1 (#80): COCO class names that threaten the tank (people, vehicles,
        animals). Configurable via ``brain.yaml`` (``reflex_block_classes``).
    lane_half_width:
        A2 (#80): a box whose **center x** is within
        ``[img_w/2 ± lane_half_width * img_w/2]`` is "in the lane".
    min_bottom_ratio:
        A2 (#80): a box whose **bottom edge** is below
        ``min_bottom_ratio * img_h`` is "close".
    steer_around:
        A3 (#80): steer magnitude (±) when avoiding a side-lane obstacle.
        The tank moves forward at ``arc_speed`` while steering this much
        (issue #105: an arc around the obstacle, not a spin-in-place).
    arc_speed:
        Forward speed while arcing around a side-lane obstacle (issue #105).
        Kept separate from ``max_speed`` (the AI cruising speed) so the arc
        speed can be tuned independently — low motor speeds may not overcome
        static friction, so the default is 40 (the normal AI cruising speed).
    max_speed / max_steer:
        AUTO_PROFILE limits (issue #31) — the UX mirror clamp; the bridge is
        the real enforcement layer.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        block_classes: Sequence[str] = ("person", "car", "truck", "bus",
                                        "bicycle", "motorcycle", "dog", "cat",
                                        "horse"),
        lane_half_width: float = 0.30,
        min_bottom_ratio: float = 0.70,
        steer_around: int = 60,
        arc_speed: int = 40,
        max_speed: int = 40,
        max_steer: int = 255,
    ) -> None:
        self.enabled = bool(enabled)
        self.block_classes = tuple(str(c) for c in block_classes)
        self.lane_half_width = float(lane_half_width)
        self.min_bottom_ratio = float(min_bottom_ratio)
        self.steer_around = int(steer_around)
        self.arc_speed = int(arc_speed)
        self.max_speed = int(max_speed)
        self.max_steer = int(max_steer)

    # ------------------------------------------------------------------
    # geometry helpers (pure)
    # ------------------------------------------------------------------
    def _lane_bounds(self, img_w: int) -> tuple:
        """(left, right) center-x bounds of the drivable lane."""
        center = img_w / 2.0
        half = self.lane_half_width * (img_w / 2.0)
        return (center - half, center + half)

    def _is_close(self, det: Mapping[str, Any], img_h: int) -> bool:
        """Box bottom edge below ``min_bottom_ratio * img_h`` = close."""
        bottom = float(det.get("y", 0.0)) + float(det.get("h", 0.0))
        return bottom > self.min_bottom_ratio * img_h

    def _is_in_lane(self, det: Mapping[str, Any], img_w: int) -> bool:
        """Box center x within the lane bounds."""
        cx = float(det.get("x", 0.0)) + float(det.get("w", 0.0)) / 2.0
        left, right = self._lane_bounds(img_w)
        return left <= cx <= right

    def _close_blockers(
        self, detections: Sequence[Mapping[str, Any]], img_w: int, img_h: int
    ) -> list:
        """All blocking + close detections (issue #108).

        The pathway must be tested against *every* close blocker, not just
        the closest one — a closer side obstacle must not override a front
        (in-lane) stop.
        """
        out = []
        for det in detections:
            if not isinstance(det, Mapping):
                continue
            if str(det.get("class_name", "")) not in self.block_classes:
                continue
            if not self._is_close(det, img_h):
                continue
            out.append(det)
        return out

    # ------------------------------------------------------------------
    # the decision
    # ------------------------------------------------------------------
    def decide(
        self,
        detections: Optional[Sequence[Mapping[str, Any]]],
        img_w: int,
        img_h: int,
        pending: Optional[Mapping[str, Any]] = None,
    ) -> ReflexResult:
        """Map detections + the pending deliberation action to a drive command.

        Logic (in priority order):
          1. **Any close in-lane (pathway) blocker** (and enabled) ->
             ``drive 0 0`` (stop), ``preempted=True`` when a pending action
             was overridden (invariant 2). The pathway is tested against
             *every* close blocker — a closer side obstacle never overrides
             a front stop (issue #108).
          2. **Close side-lane blocker, pathway clear** (and enabled) ->
             **arc around** the closest one: move forward at ``arc_speed``
             while steering **away** (issue #105: a side obstacle implies
             *moving around* it, not spinning in place).
             obstacle left  -> ``speed=arc_speed, steer = +steer_around`` (turn right),
             obstacle right -> ``speed=arc_speed, steer = -steer_around`` (turn left).
          3. **Clear** -> pass the pending action through (drive clamped to
             the AUTO_PROFILE; pan/tilt with its angle), or ``drive 0 0``
             idle keep-alive when there is no pending action.
        """
        pending = pending if isinstance(pending, Mapping) else None
        preempted = pending is not None

        if self.enabled and detections:
            # Issue #108: test the PATHWAY FIRST, against every close
            # blocker — a front (in-lane) stop always wins, even when a
            # side obstacle is closer. Only when the pathway is clear do
            # we arc around the closest side obstacle.
            blockers = self._close_blockers(detections, img_w, img_h)
            for det in blockers:
                if self._is_in_lane(det, img_w):
                    cls = str(det.get("class_name", "obstacle"))
                    return ReflexResult(
                        cmd="drive", speed=0, steer=0,
                        preempted=preempted,
                        reason=f"stop: {cls} in lane",
                    )
            side = [d for d in blockers if not self._is_in_lane(d, img_w)]
            if side:
                # Closest (lowest box bottom) side blocker.
                obstacle = max(
                    side,
                    key=lambda d: float(d.get("y", 0.0)) + float(d.get("h", 0.0)),
                )
                cls = str(obstacle.get("class_name", "obstacle"))
                # Side-lane: steer away from the obstacle (wheels.h, issue #85:
                # steer > 0 = right, steer < 0 = left).
                cx = float(obstacle.get("x", 0.0)) + float(obstacle.get("w", 0.0)) / 2.0
                if cx < img_w / 2.0:
                    return ReflexResult(
                        cmd="drive", speed=self.arc_speed, steer=self.steer_around,
                        preempted=preempted,
                        reason=f"arc-around: {cls} left",
                    )
                return ReflexResult(
                    cmd="drive", speed=self.arc_speed, steer=-self.steer_around,
                    preempted=preempted,
                    reason=f"arc-around: {cls} right",
                )

        # --- clear (or obstacle avoidance disabled) ---
        if pending is not None:
            cmd = str(pending.get("cmd", ""))
            if cmd == "drive":
                # Clamp to the AUTO_PROFILE (issue #31), then to the
                # ReflexResult schema bounds (±255). The bridge is the real
                # enforcement layer (±255); we are always within it.
                speed = self._clamp(int(pending.get("speed", 0)), self.max_speed)
                steer = self._clamp(int(pending.get("steer", 0)), self.max_steer)
                return ReflexResult(
                    cmd="drive", speed=speed, steer=steer,
                    preempted=False,
                    reason=str(pending.get("reason", "pending drive")),
                )
            if cmd == "pan":
                return ReflexResult(
                    cmd="pan", preempted=False,
                    reason=str(pending.get("reason", "pending pan")),
                )
            if cmd == "tilt":
                return ReflexResult(
                    cmd="tilt", preempted=False,
                    reason=str(pending.get("reason", "pending tilt")),
                )
            # Unknown/invalid pending cmd -> treat as no pending action.
            return ReflexResult(
                cmd="drive", speed=0, steer=0,
                preempted=False,
                reason=f"pending action ignored (cmd={cmd!r})",
            )

        return ReflexResult(
            cmd="drive", speed=0, steer=0, preempted=False, reason="idle"
        )

    def to_bridge_cmd(
        self, result: ReflexResult, pending: Optional[Mapping[str, Any]]
    ) -> Optional[dict]:
        """Translate a :class:`ReflexResult` into the bridge socket command.

        ``drive`` -> ``{"cmd":"drive","speed":...,"steer":...}`` (the values
        the reflex decided — a stop is ``0 0``, a passthrough is the clamped
        pending drive); ``pan``/``tilt`` -> ``{"cmd":...,"angle":...}`` (the
        angle comes from the pending action that produced the result). The
        bridge is the real enforcement layer (issue #31); this is the UX
        mirror. A stop and a passthrough are both ``drive`` here, so this is
        a pure passthrough of ``result`` — it never re-introduces a pending
        value the reflex overrode.

        Returns ``None`` for a ``pan``/``tilt`` result whose pending angle is
        missing, ``None`` or not an integer (issue #164): there is nothing to
        apply, so the caller sends nothing (not a stop).
        """
        if result.cmd in ("pan", "tilt"):
            angle = _angle(pending, result.cmd)
            if angle is None:
                # schemas.Action: pan/tilt None = "leave as is" -> nothing to
                # send. The caller must not treat this as a stop.
                return None
            return {"cmd": result.cmd, "angle": angle}
        return {"cmd": "drive", "speed": int(result.speed), "steer": int(result.steer)}

    @staticmethod
    def _clamp(value: int, limit: int) -> int:
        """Clamp ``value`` to ``±limit`` and to the ReflexResult schema (±255)."""
        bound = min(int(limit), 255)
        return max(-bound, min(bound, int(value)))


class ReflexLoop:
    """Run ``grab -> detect -> decide -> bridge`` at ``hz`` (D3: 10 Hz).

    The deliberation loop (T5) writes its proposed Action to a thread-safe
    pending-action slot; the reflex loop reads it each tick via the
    ``pending_action`` callable. This is the single-writer path to the bridge
    (invariant 1).

    * ``grabber.read_latest()`` -> ``None`` => the pending slot is cleared and
      the tick sends ``drive 0 0`` (invariant 4; #140: nothing resumes when
      frames return).
    * A pending ``drive`` older than ``pending_ttl_s`` is cleared and the tick
      idles (#140). The age comes from ``pending_snapshot`` (the slot's
      atomic ``snapshot()``); without it no age is known and no TTL applies.
    * ``localai.detect()`` not ok => ``drive 0 0`` (invariant 4) —
      only when ``controller.enabled`` is True (issue #99); when disabled
      the detector is skipped entirely and the pending action passes through.
    * ``bridge.send()`` not ok => keep sending ``drive 0 0`` (the stop is
      retried until the bridge is back; never raises).
    * ``modes`` (#195, a :class:`~brain.control_modes.ControlModeMonitor`):
      while the drive mode is not ``ai`` the tick sends nothing and clears
      the pending slot. A ``code: mode`` reply from the bridge is quiet: it
      marks the brain paused until the next state read. Without ``modes``
      (``None``, unit-test use only) there is no mode gate.
    * ``start()`` / ``stop()`` are idempotent; ``stop()`` sends one final
      ``drive 0 0`` before the thread exits, unless the cached drive mode is
      ``human`` (the bridge already stopped the tank on that switch).
    """

    def __init__(
        self,
        grabber: Any,
        localai: Any,
        controller: ReflexController,
        bridge: Any,
        pending_action: Optional[Callable[[], Optional[dict]]] = None,
        pending_clear: Optional[Callable[[], None]] = None,
        *,
        hz: int = 10,
        min_confidence: float = 0.5,
        modes: Any = None,
        pending_snapshot: Optional[Callable[[], tuple]] = None,
        pending_ttl_s: float = DEFAULT_PENDING_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._grabber = grabber
        self._localai = localai
        self._controller = controller
        self._bridge = bridge
        self._pending_action = pending_action or (lambda: None)
        # issue #140: ``(action, age_s)`` read atomically from the slot. Without
        # it the age is unknown and the TTL is not applied (unit-test fakes).
        self._pending_snapshot = pending_snapshot
        self._pending_ttl_s = float(pending_ttl_s)
        if pending_action is not None and pending_snapshot is None:
            # issue #140 (fix 3): a caller that gives only the get() callable
            # silently loses the TTL; say so once, at construction.
            logger.warning("reflex: no pending_snapshot given; the pending drive TTL "
                           "(%.1f s) is NOT enforced", self._pending_ttl_s)
        self._clock = clock
        self._last_expiry_log: Optional[float] = None
        # #101: consume-once hook — clears the pending slot after a one-shot
        # pan/tilt is applied (so it is not re-sent every tick).
        self._pending_clear = pending_clear or (lambda: None)
        self._hz = max(1, int(hz))
        self._min_confidence = float(min_confidence)
        self._modes = modes
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.ticks = 0
        self.stops_sent = 0
        # T6 (#82): the last decision, for Brain.state() observability.
        # Written under _lock each tick; read as a copy (never mutated).
        self._last_result: Optional[ReflexResult] = None
        self.last_tick_at: Optional[float] = None  # epoch seconds, set after each tick

    # -- lifecycle ------------------------------------------------------
    @property
    def running(self) -> bool:
        """True while the loop thread is alive (issue #210 health)."""
        t = self._thread
        return t is not None and t.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="reflex-loop", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            t = self._thread
            self._thread = None
        if t is not None:
            t.join(timeout=2.0)
        # One final stop so the tank is never left coasting (invariant 2).
        # #195: not in human drive mode (the bridge stopped the tank when it
        # switched, and the brain must send nothing then).
        if self._cached_drive_human():
            return
        self._send_idle()

    def _cached_drive_human(self) -> bool:
        """True when the cached bridge snapshot says drive mode is human.

        Reads the cache only (no bridge I/O), so ``stop()`` never blocks on it.
        """
        if self._modes is None:
            return False
        try:
            return bool(self._modes.peek().drive_human)
        except Exception:
            return False

    # -- internals ------------------------------------------------------
    @property
    def last_result(self) -> Optional[dict]:
        """The last :class:`ReflexResult` as a dict, or ``None`` before
        the first tick. Thread-safe (T6: feeds ``Brain.state()``)."""
        with self._lock:
            r = self._last_result
            return r.model_dump() if r is not None else None

    def _send(self, cmd: Mapping[str, Any]) -> bool:
        """Send one command to the bridge; return True iff it was confirmed.

        Confirmed means the bridge replied ``{"ok": True}`` (#137: ``ok`` means
        the ESP executed the command). A ``code: mode`` reply (#195) pauses the
        brain until the next state read. Exceptions propagate.
        """
        res = self._bridge.send(cmd)
        if isinstance(res, Mapping) and res.get("code") == "mode":
            # #195: a mode switch raced this send. Not an error: no log, no
            # exception; the brain pauses until the next state read.
            self._mark_mode_rejected()
        return isinstance(res, Mapping) and res.get("ok") is True

    def _send_idle(self) -> None:
        try:
            self._send(IDLE_CMD)
            self.stops_sent += 1
        except Exception:
            pass  # the bridge client never raises; belt and braces.

    def _mark_mode_rejected(self) -> None:
        if self._modes is None:
            return
        try:
            self._modes.mode_rejected()
        except Exception:
            pass

    def _mode_snapshot(self) -> Any:
        """The current control-mode snapshot, or ``None`` when no monitor is wired.

        A failing monitor counts as paused (fail-safe): the returned stub has
        ``drive_ai`` False.
        """
        if self._modes is None:
            return None
        try:
            return self._modes.current()
        except Exception:
            return parse_control_state(None)

    def _pending(self) -> Optional[dict]:
        try:
            return self._pending_action()
        except Exception:
            return None

    def _consume_pending(self) -> None:
        """Clear the pending slot after applying a one-shot pan/tilt (#101),
        or when a drive is expired or the camera drops out (#140).

        Never raises (a failing clear must not kill the loop).
        """
        try:
            self._pending_clear()
        except Exception:
            pass

    def _pending_fresh(self) -> Optional[dict]:
        """The pending action, with an expired *drive* removed (issue #140).

        A drive older than ``pending_ttl_s`` is cleared (once: the clear empties
        the slot, so the next tick sees nothing) and ``None`` is returned, so the
        tick idles. Pan/tilt are one-shot and never expire here. Logs at info,
        at most every ``_EXPIRY_LOG_EVERY_S``. Never raises.
        """
        if self._pending_snapshot is None:
            return self._pending()
        try:
            action, age = self._pending_snapshot()
        except Exception:
            return None
        if action is None:
            return None
        if (str(action.get("cmd", "")) == "drive" and age is not None
                and age > self._pending_ttl_s):
            self._consume_pending()
            now = self._clock()
            if self._last_expiry_log is None or now - self._last_expiry_log >= _EXPIRY_LOG_EVERY_S:
                self._last_expiry_log = now
                logger.info("reflex: pending drive expired (age %.1f s > ttl %.1f s); "
                            "idling until a fresh decision", age, self._pending_ttl_s)
            return None
        return action

    def _loop(self) -> None:
        period = 1.0 / self._hz
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self._tick()
            except Exception:
                # A tick must never kill the loop: fall back to stop (#195:
                # but not while the drive mode is human).
                if not self._cached_drive_human():
                    self._send_idle()
            self.ticks += 1
            self.last_tick_at = time.time()
            elapsed = time.monotonic() - t0
            self._stop.wait(max(0.001, period - elapsed))

    def _tick(self) -> None:
        # #195: the bridge's drive mode decides first. Not ai (human, or
        # unknown because the bridge can't be read): send nothing, clear the
        # pending action, and skip the camera and perception work.
        snap = self._mode_snapshot()
        if snap is not None and not snap.drive_ai:
            self._consume_pending()
            with self._lock:
                self._last_result = ReflexResult(
                    cmd="drive", speed=0, steer=0, preempted=False,
                    reason=f"paused: {snap.paused_reason or 'drive is not ai'}",
                )
            return

        frame = self._grabber.read_latest()
        if frame is None:
            # invariant 4: no frame => stop. #140: and forget the pending drive,
            # so it cannot resume when frames come back before a new decision.
            self._consume_pending()
            self._send_idle()
            return

        # #99: only call detect() when obstacle avoidance is actually enabled.
        # When disabled (the default until depth/T15 lands), a dead or missing
        # detector must not block the VLM path — the pending action passes
        # through. When enabled, a detect() failure is still a hard stop
        # (invariant 4: perception dead => stop).
        # The JPEG is only needed by detect(), so it is encoded here, inside
        # the enabled branch (issue #164): a disabled tick never encodes.
        if self._controller.enabled:
            img_b64 = frame_to_b64(frame)
            if img_b64 is None:
                self._send_idle()  # invariant 4: unencodable frame => stop
                return
            det = self._localai.detect(img_b64, min_confidence=self._min_confidence)
            if not isinstance(det, Mapping) or not det.get("ok"):
                self._send_idle()  # invariant 4: server unreachable => stop
                return
            detections = det.get("detections", [])
        else:
            detections = []

        pending = self._pending_fresh()
        # Image size: the detection payload carries it when the server
        # provides it; otherwise the controller's geometry is relative to
        # the frame the grabber produced. We pass the frame's own size when
        # available (numpy shape), else 1x1. The (1, 1) fallback is only
        # reached when the frame has no .shape and avoidance is enabled. Then
        # the geometry is taken against 1 px: almost every box is "close"
        # (bottom edge > 0.7 px) and "out of lane" (lane = [0.35, 0.65] px),
        # so a centred obstacle yields an arc-around (forward at arc_speed,
        # steering away), not a front stop.
        img_w, img_h = _frame_size(frame)
        result = self._controller.decide(
            detections, img_w, img_h, pending
        )
        with self._lock:
            self._last_result = result
        cmd = self._controller.to_bridge_cmd(result, pending)
        # #101: consume-once. A one-shot pan/tilt is applied once; clear the
        # pending slot so the reflex loop stops re-sending it every tick.
        # (drive is not consumed here: it stays until it expires (#140 TTL),
        # is re-proposed, or the slot is cleared.)
        # issue #164: a pan/tilt with no usable angle is consumed too (a
        # one-shot no-op) so it cannot block the following ticks.
        if result.cmd in ("pan", "tilt"):
            self._consume_pending()
            if snap is not None and not snap.camera_ai:
                # #195: the camera is human. The brain drives on, but sends
                # no pan/tilt (the pending one is consumed above).
                with self._lock:
                    self._last_result = result.model_copy(
                        update={"reason": "pan/tilt not sent: camera is human"})
                return
        if cmd is None:
            return  # no usable angle: nothing to apply, no stop sent
        self._send(cmd)


def _angle(pending: Optional[Mapping[str, Any]], key: str) -> Optional[int]:
    """The pending pan/tilt angle as an int, or ``None`` if there is none.

    ``None``, a value that is not an integer (``"abc"``, ``nan``, ``inf``) all
    mean "no angle" (issue #164). Never raises.

    Deliberate change (issue #164): a pan/tilt whose key is *missing* is also
    "no angle". The old code defaulted to 90 here. Production always includes
    the key (``Action.model_dump()`` emits ``pan``/``tilt``, possibly ``None``),
    so the default only ever applied to hand-built dicts.
    """
    if not isinstance(pending, Mapping):
        return None
    value = pending.get(key)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _frame_size(frame: Any) -> tuple:
    """(w, h) of a numpy-style frame, else (1, 1)."""
    shape = getattr(frame, "shape", None)
    if isinstance(shape, tuple) and len(shape) >= 2:
        try:
            return (int(shape[1]), int(shape[0]))
        except (TypeError, ValueError):
            pass
    return (1, 1)
