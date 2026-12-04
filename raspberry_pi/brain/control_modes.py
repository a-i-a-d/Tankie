"""The bridge control modes as the brain sees them (issue #195, after #193).

The serial bridge decides who may drive and aim the camera (``control``:
``{"drive": "ai"|"human", "camera": "ai"|"human"}``, plus ``maintenance``).
The brain reads that state with ``{"cmd": "state"}`` over the bridge socket
and gates its own behaviour on it:

* **drive ``ai``** — the brain may drive (reflex + deliberation run).
* **drive ``human``, or unknown** — the brain is *paused*: no drive, no pan or
  tilt, no VLM calls, and the pending action is cleared. "Unknown" (the bridge
  is down, or its reply has no usable ``control`` block) is treated as paused:
  that is the fail-safe default.
* **camera ``human``** while drive is ``ai`` — the brain still drives but sends
  no pan/tilt, and the deliberation prompt tells the model it does not control
  the camera. The current pan/tilt comes from the bridge's ``last_state``.

Transitions (reported to ``on_change`` by :class:`ControlModeMonitor`):
  * ``"human"``   — a readable ``human`` reading after an ``ai`` session (the
    switch counts even if the brain was paused, unreadable, in between);
  * ``"paused"``  — the brain stopped being allowed to drive for another reason
    (bridge unreachable, unreadable reply);
  * ``"resumed"`` — the brain may drive again.

``epoch`` counts those reported transitions (each one bumps it). The deliberation loop uses it to
discard a VLM answer that was requested in an earlier ``ai`` session.

No I/O in the pure parts (:func:`parse_control_state`, :class:`ControlSnapshot`).
:class:`ControlModeMonitor` does the bridge read and never raises.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Optional

__all__ = [
    "ControlSnapshot",
    "ControlModeMonitor",
    "MODE_POLL_S",
    "parse_control_state",
]

logger = logging.getLogger("brain.control_modes")

# How often the brain re-reads the bridge state at most (issue #195: a state
# read is one tiny socket round trip; 4 per second is negligible next to the
# 10 Hz reflex loop, and a mode switch is picked up within a quarter second).
MODE_POLL_S = 0.25

_MODES = ("ai", "human")


@dataclass(frozen=True)
class ControlSnapshot:
    """One reading of the bridge control modes.

    ``paused_reason`` is ``None`` only when the brain may drive (drive mode is
    ``ai`` and the reading is good). ``epoch`` is set by the monitor.
    """

    readable: bool
    drive: Optional[str]
    camera: Optional[str]
    maintenance: bool
    pan: Optional[int]
    tilt: Optional[int]
    paused_reason: Optional[str]
    epoch: int = 0
    # The ESP's last broadcast speed/steer (``last_state``), for the human-drive
    # recorder (#196). None when unreadable or not yet reported.
    speed: Optional[int] = None
    steer: Optional[int] = None
    # The bridge's link to the ESP (its ``link_up`` flag). When False, speed and
    # steer in ``last_state`` are stale and must not be recorded (#196).
    link_up: bool = False

    @property
    def drive_ai(self) -> bool:
        """True only when the brain is allowed to drive right now."""
        return self.paused_reason is None and self.drive == "ai"

    @property
    def camera_ai(self) -> bool:
        """True when the brain may send pan/tilt (camera mode ``ai``)."""
        return self.readable and self.camera == "ai"

    @property
    def drive_human(self) -> bool:
        """True when the bridge reports drive mode ``human``."""
        return self.readable and self.drive == "human"


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def parse_control_state(reply: Any, *, epoch: int = 0) -> ControlSnapshot:
    """Build a :class:`ControlSnapshot` from a bridge ``state`` reply.

    Accepts the bridge's state dict (``control``, ``maintenance``,
    ``last_state``). The reply carries no ``ok`` key on success, so only
    ``ok: false`` is treated as an error. Anything else that is not a usable
    ``control`` block (not a dict, missing or unknown ``drive``) is unreadable
    and therefore paused. Never raises.
    """
    unreadable = ControlSnapshot(
        readable=False, drive=None, camera=None, maintenance=False,
        pan=None, tilt=None, paused_reason="bridge state unreadable", epoch=epoch,
    )
    if not isinstance(reply, Mapping):
        return unreadable
    if reply.get("ok") is False:
        error = reply.get("error")
        reason = "bridge unreachable" if not error else f"bridge state unreadable ({str(error)[:120]})"
        return replace(unreadable, paused_reason=reason)
    control = reply.get("control")
    if not isinstance(control, Mapping):
        return unreadable
    drive = control.get("drive")
    if drive not in _MODES:
        return unreadable
    camera = control.get("camera")
    if camera not in _MODES:
        camera = None  # unknown camera mode: treated as human (no pan/tilt)
    last_state = reply.get("last_state")
    if not isinstance(last_state, Mapping):
        last_state = {}
    paused_reason = None if drive == "ai" else "drive mode is human"
    return ControlSnapshot(
        readable=True,
        drive=drive,
        camera=camera,
        maintenance=reply.get("maintenance") is True,
        pan=_int_or_none(last_state.get("pan")),
        tilt=_int_or_none(last_state.get("tilt")),
        paused_reason=paused_reason,
        epoch=epoch,
        speed=_int_or_none(last_state.get("speed")),
        steer=_int_or_none(last_state.get("steer")),
        link_up=reply.get("link_up") is True,
    )


class ControlModeMonitor:
    """Cached, thread-safe reader of the bridge control modes.

    ``current()`` returns the cached snapshot and re-reads the bridge when the
    cache is older than ``poll_s`` (lazy: the reflex and deliberation loops
    call it, so there is no extra thread). ``peek()`` never touches the bridge.
    ``mode_rejected()`` marks the brain paused after a ``code: mode`` reply and
    forces a re-read on the next ``current()``.

    ``on_change(kind, snapshot)`` is called (outside the lock) on each effective
    change, with ``kind`` in ``"human" | "paused" | "resumed"`` (see the module
    docstring). A failing callback is logged, never raised.
    """

    def __init__(
        self,
        bridge: Any,
        *,
        poll_s: float = MODE_POLL_S,
        on_change: Optional[Callable[[str, ControlSnapshot], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bridge = bridge
        self._poll_s = max(0.0, float(poll_s))
        self._on_change = on_change
        self._clock = clock
        self._lock = threading.Lock()          # guards the fields below
        self._refresh_lock = threading.Lock()  # one bridge read at a time
        self._snap = parse_control_state(None)  # "unreadable" until the first read
        self._last_read: Optional[float] = None
        self._last_drive: Optional[str] = None  # last readable drive mode
        self._effective_ai = False
        self._epoch = 0

    # -- reads -------------------------------------------------------------
    def peek(self) -> ControlSnapshot:
        """The cached snapshot, without any bridge I/O."""
        with self._lock:
            return self._snap

    def current(self) -> ControlSnapshot:
        """The snapshot, re-reading the bridge if the cache is stale. Never raises."""
        if self._is_fresh():
            with self._lock:
                return self._snap
        with self._refresh_lock:
            if self._is_fresh():  # another thread refreshed while we waited
                with self._lock:
                    return self._snap
            return self._read()

    def refresh(self) -> ControlSnapshot:
        """Read the bridge state now, whatever the cache says. Never raises."""
        with self._refresh_lock:
            return self._read()

    def _is_fresh(self) -> bool:
        with self._lock:
            last = self._last_read
        return last is not None and self._clock() - last < self._poll_s

    def _read(self) -> ControlSnapshot:
        """One bridge read (caller holds ``_refresh_lock``). An unreadable bridge means paused."""
        try:
            reply = self._bridge.send({"cmd": "state"})
        except Exception as exc:  # noqa: BLE001 - a bad bridge is data, not a crash
            reply = {"ok": False, "error": type(exc).__name__}
        return self._apply(parse_control_state(reply))

    def _apply(self, new: ControlSnapshot) -> ControlSnapshot:
        kind: Optional[str] = None
        with self._lock:
            new_ai = new.drive_ai
            # "human" = a readable human reading whose last *readable* drive
            # mode was ai. It also counts when the brain was paused (unreadable)
            # in between, e.g. a bridge restart. Once it fires, _last_drive is
            # "human", so repeated human readings do not fire again. A human
            # reading with no earlier ai session (startup) does not fire.
            explicit_human = new.drive_human and self._last_drive == "ai"
            if new_ai != self._effective_ai or explicit_human:
                self._epoch += 1
                if new_ai:
                    kind = "resumed"
                elif explicit_human:
                    kind = "human"
                else:
                    kind = "paused"
                logger.info(
                    "control: brain %s (drive=%s camera=%s%s)",
                    "may drive" if new_ai else "paused",
                    new.drive, new.camera,
                    f"; {new.paused_reason}" if new.paused_reason else "",
                )
            self._effective_ai = new_ai
            if new.readable:
                self._last_drive = new.drive
            self._snap = replace(new, epoch=self._epoch)
            self._last_read = self._clock()
            snap = self._snap
        if kind is not None and self._on_change is not None:
            try:
                self._on_change(kind, snap)
            except Exception as exc:  # noqa: BLE001
                logger.warning("control: on_change(%s) failed: %s", kind, exc)
        return snap

    # -- writes from the send path -------------------------------------------
    def mode_rejected(self) -> None:
        """A send got ``code: mode``: the brain is paused until the next read.

        Quiet by design (issue #195): the bridge may reject a command during a
        mode switch, so this only marks the cache and forces a re-read.
        """
        with self._lock:
            self._snap = replace(
                self._snap, paused_reason="bridge rejected a command (mode)")
            self._last_read = None
