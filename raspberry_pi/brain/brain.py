"""Brain orchestrator — the glue that makes the brain a runnable program (issue #82, T6).

The :class:`Brain` owns all brain components and starts/stops them in a safe
order. It is the single entry point for ``python3 -m brain`` (the T12
systemd target) and the data source for ``Brain.state()`` (the MCP
``state()`` tool, T8).

Wiring (the single-writer invariant, invariant 1): the Brain creates **one**
:class:`~brain.pending_action.PendingAction` slot and **one**
:class:`~brain.task_queue.TaskQueue`, then wires
``ReflexLoop(pending_action=slot.get)`` and
``DeliberationLoop(pending_action=slot, task_queue=tq)``. The deliberation
loop (T5) only *proposes* into the slot; the reflex loop (T4) is the *sole*
bridge writer.

Safety invariants enforced here:
  * **Invariant 1** (single writer) — the Brain never talks to the bridge
    directly; only the reflex loop writes drive commands. (The control-mode
    monitor only *reads* the bridge state.)
  * **Invariant 4** (never crash) — a component that fails to construct or
    start is *logged and skipped*; the brain continues with what it has
    (a dead perception stack is a stop, never a free drive).
  * **Keep-alive** (issue #82 "decided context") — in ``ai`` drive mode the
    reflex loop sends an idle ``drive 0 0`` every tick (10 Hz) and one final
    ``drive 0 0`` in ``stop()``; the Brain "owns keep-alive" by keeping the
    reflex loop alive and guaranteeing ``stop()`` runs it (a stale command
    can't persist).
  * **Control modes** (issue #195) — the bridge's drive mode gates both loops:
    while it is not ``ai`` (or cannot be read) nothing is sent and no VLM call
    is made. A switch to ``human`` cancels or pauses the task
    (``human_mode_task``), and the pending action is always cleared.

Start order (each step idempotent; a failure is logged and the brain
continues with what it has):
  1. BridgeClient      (the sole bridge writer — one-shot per command)
  2. FrameGrab         (perception)
  3. LocalAIClient     (inference)
  4. ReflexLoop        (safety net — starts first among the loops)
  5. DeliberationLoop  (slow thinker)
  6. HumanDriveRecorder (issue #196; only when ``record_human_drive`` is on;
     reads the grabber and the control modes, never the bridge's drive path)
  7. the live state writer (issue #210; a thread that writes ``state()`` to
     ``brain_state_file``, at most every 500 ms; only when that path is set)

Stop order (reverse):
  0. the live state writer stops first (no snapshot of half-stopped loops)
  1. HumanDriveRecorder.stop()
  2. DeliberationLoop.stop()
  3. ReflexLoop.stop()          (sends final ``drive 0 0``)
  4. FrameGrab.stop()
  5. LocalAIClient.close()

No IP addresses or model names in this module (A4); all paths and rates come
from :class:`~brain.config.BrainConfig`.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from .config import BrainConfig
from .control_modes import MODE_POLL_S, ControlModeMonitor, ControlSnapshot
from .deliberate import DeliberationLoop, read_tank_state
from .human_record import HumanDriveRecorder
from .live_state import write_live_state
from .pending_action import PendingAction
from .reflex import ReflexController, ReflexLoop
from .task_queue import TaskQueue

__all__ = ["Brain", "read_task_file", "write_task_file"]

logger = logging.getLogger("brain.brain")

# How often the task-file poller checks for an external task change (Q5/A5:
# the cross-process channel). One tiny read per interval — negligible.
_TASK_POLL_S = 0.5

# How long ``run(once=True)`` lets the loops tick before the clean stop
# (A8: one bounded reflex idle cycle + one deliberation tick if a task is set).
_ONCE_SETTLE_S = 1.2

# The live state file (issue #210): written at most every _STATE_WRITE_S, and
# soon after a change (the dirty flag). A failing write is logged at most once
# per _STATE_LOG_INTERVAL_S.
_STATE_WRITE_S = 0.5        # the rate limit: at most one write per this interval
_STATE_HEARTBEAT_S = 1.0    # a write at least this often (keeps written_at fresh)
_STATE_LOG_INTERVAL_S = 30.0


# ---------------------------------------------------------------------------
# task file (Q5/A5: the cross-process task channel)
# ---------------------------------------------------------------------------
from .task_file import _parse_task_file, read_task_file, write_task_file  # noqa: F401 (re-export)


def _safe_start(component: Any, name: str) -> bool:
    """Call ``component.start()`` if present; log + swallow any failure.

    Returns ``True`` when the component started (or had nothing to start),
    ``False`` when its ``start()`` raised (the brain skips it and continues).
    """
    if component is None:
        return True
    start = getattr(component, "start", None)
    if start is None:
        return True
    try:
        start()
        return True
    except Exception as exc:  # noqa: BLE001 - a failing component must not kill the brain
        logger.warning("brain: %s start() failed: %s", name, exc)
        return False


class Brain:
    """Owns all brain components; starts/stops them in a safe order.

    Every component is injectable (matching the T2/T3 injection pattern) so
    the offline test suite runs with fakes; the defaults construct the real
    ones from :class:`BrainConfig`.

    * ``start()`` — idempotent; start order bridge → grabber → localai →
      reflex → deliberation; a component that fails to start is logged +
      skipped (the brain continues with what it has).
    * ``stop()`` — idempotent; reverse order (deliberation → reflex (final
      ``drive 0 0``) → grabber → localai.close()); never raises.
    * ``run(once=False)`` — installs SIGINT/SIGTERM handlers (A4) then blocks
      on a stop-event until ``stop()``/a signal; ``once=True`` (the A1/A8
      ``--once`` path) settles for one bounded cycle, then stops cleanly.
    * ``set_task(task)`` / ``clear_task()`` — update the in-memory
      :class:`TaskQueue` **and** the task file (Q5), so in-process and
      CLI/MCP agree.
    * ``state()`` — the full snapshot (A3): ``tank`` (via
      :func:`read_tank_state`, Q6), ``task``, ``pending_action``,
      ``last_vlm``, ``last_reflex``, ``last_deliberation``, ``modes``,
      ``health``, ``liveness``, a ``config`` summary and ``human_recording``.
      The live state writer publishes it to ``brain_state_file`` (#210).
    """

    def __init__(
        self,
        config: BrainConfig,
        *,
        bridge: Any = None,
        grabber: Any = None,
        localai: Any = None,
        controller: Any = None,
        reflex_loop: Any = None,
        deliberation_loop: Any = None,
        task_queue: Any = None,
        pending_action: Any = None,
        modes: Any = None,
        recorder: Any = None,
    ) -> None:
        self._cfg = config
        self._task_queue = task_queue if task_queue is not None else TaskQueue()
        self._pending = pending_action if pending_action is not None else PendingAction()

        # -- construct (or adopt) the components, in start order ----------
        self._bridge = bridge if bridge is not None else self._build_bridge()
        # #195: one shared monitor reads the bridge control modes for both
        # loops. Its transitions clear the pending action and, for "cancel",
        # the task.
        self._modes = (
            modes if modes is not None
            else ControlModeMonitor(
                self._bridge, poll_s=MODE_POLL_S, on_change=self._on_mode_change)
        )
        self._grabber = grabber if grabber is not None else self._build_grabber()
        self._localai = localai if localai is not None else self._build_localai()
        self._controller = (
            controller if controller is not None else self._build_controller()
        )
        self._reflex = (
            reflex_loop if reflex_loop is not None else self._build_reflex()
        )
        self._deliberation = (
            deliberation_loop
            if deliberation_loop is not None
            else self._build_deliberation()
        )
        # #196: human-drive recorder, built only when record_human_drive is on.
        self._recorder = recorder if recorder is not None else self._build_recorder()

        # #210: the live state writer. _state_dirty is set (never waited on by
        # a loop) when something changed; the writer thread does the file I/O.
        # No brain lock is held by the writer or by the setters.
        self._state_dirty = threading.Event()
        self._state_stop = threading.Event()
        self._state_writer: Optional[threading.Thread] = None
        self._state_write_errors = 0
        self._state_log_at: Optional[float] = None

        self._lock = threading.Lock()
        # Guards the task (queue + task file) against the poller's read-and-set
        # racing set_task/clear_task (issue #195 follow-up): without it a poller
        # that read the old task before a clear could put it back.
        self._task_lock = threading.Lock()
        self._started = False
        self._started_order: List[Any] = []
        self._stop_event = threading.Event()
        self._poller_stop = threading.Event()
        self._task_poller: Optional[threading.Thread] = None
        self._last_written_task: Optional[str] = None
        self._signal_handlers_installed = False

    # -- construction helpers (each returns the component or None) --------
    def _build_bridge(self) -> Any:
        from .bridge_client import BridgeClient

        try:
            return BridgeClient(self._cfg.bridge_socket, timeout_s=1.0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: BridgeClient construction failed: %s", exc)
            return None

    def _build_grabber(self) -> Any:
        from .frame_grab import build_frame_grab

        try:
            return build_frame_grab(self._cfg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: FrameGrab construction failed: %s", exc)
            return None

    def _build_localai(self) -> Any:
        from .localai_client import LocalAIClient

        try:
            return LocalAIClient(self._cfg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: LocalAIClient construction failed: %s", exc)
            return None

    def _build_controller(self) -> ReflexController:
        ap = self._cfg.auto_profile
        try:
            return ReflexController(
                enabled=bool(self._cfg.reflex_obstacle_enabled),
                block_classes=self._cfg.reflex_block_classes,
                lane_half_width=self._cfg.reflex_lane_half_width,
                min_bottom_ratio=self._cfg.reflex_min_bottom_ratio,
                steer_around=self._cfg.reflex_steer_around,
                arc_speed=self._cfg.reflex_arc_speed,
                max_speed=ap.max_speed,
                max_steer=ap.max_steer,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: ReflexController construction failed: %s", exc)
            return ReflexController()

    def _build_reflex(self) -> Any:
        if self._bridge is None or self._grabber is None or self._localai is None:
            logger.warning(
                "brain: reflex loop not constructed (a prerequisite component "
                "is unavailable) — the tank stays stopped (invariant 4)"
            )
            return None
        try:
            return ReflexLoop(
                self._grabber,
                self._localai,
                self._controller,
                self._bridge,
                pending_action=self._pending.get,
                # #101: consume-once — after the reflex loop applies a one-shot
                # pan/tilt it clears the slot so it is not re-sent every tick.
                pending_clear=self._pending.clear,
                hz=self._cfg.reflex_hz,
                modes=self._modes,
                # #140: a pending drive older than the TTL is expired; the
                # snapshot gives the action and its age from one lock.
                pending_snapshot=getattr(self._pending, "snapshot", None),
                pending_ttl_s=self._cfg.pending_drive_ttl_s,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: ReflexLoop construction failed: %s", exc)
            return None

    def _build_deliberation(self) -> Any:
        if self._grabber is None or self._localai is None:
            logger.warning(
                "brain: deliberation loop not constructed (a prerequisite "
                "component is unavailable)"
            )
            return None
        try:
            return DeliberationLoop(
                self._grabber,
                self._localai,
                pending_action=self._pending,
                task_queue=self._task_queue,
                state_file=self._cfg.state_file,
                hz=self._cfg.deliberate_hz,
                frames=self._cfg.deliberate_frames,
                system_prompt=self._cfg.deliberate_system_prompt,
                user_prompt_template=self._cfg.deliberate_user_prompt_template,
                # issue #109: skip the VLM call when the newest distinct
                # frame is older than this (frozen camera = no motion call).
                max_frame_age_s=self._cfg.deliberate_max_frame_age_s,
                # issue #140 (fix 1): drop a proposal whose decision age is too old.
                max_decision_age_s=self._cfg.deliberate_max_decision_age_s,
                modes=self._modes,
                # #210: publish the state soon after each VLM decision.
                on_decision=self._mark_state_dirty,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: DeliberationLoop construction failed: %s", exc)
            return None

    def _build_recorder(self) -> Any:
        if not self._cfg.record_human_drive:
            return None  # decision A10: off by default; nothing is built
        if self._grabber is None or not self._cfg.data_log_dir:
            logger.warning(
                "brain: human-drive recording is on but unavailable (needs a camera "
                "grabber and data_log_dir); not recording")
            return None
        try:
            return HumanDriveRecorder(
                self._grabber,
                self._modes,
                self._cfg.data_log_dir,
                hz=self._cfg.record_human_hz,
                max_mb=self._cfg.record_human_max_mb,
                min_free_mb=self._cfg.record_human_min_free_mb,
                enabled=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: HumanDriveRecorder construction failed: %s", exc)
            return None

    # -- control modes (issue #195) -------------------------------------
    def _on_mode_change(self, kind: str, snap: ControlSnapshot) -> None:
        """Apply a drive-mode transition (called by the monitor, never raises).

        Always clears the pending action, so returning to ``ai`` never resumes
        a stale proposal. On an explicit ``ai`` -> ``human`` switch the task is
        cancelled (``human_mode_task: cancel``) or kept (``pause``).
        """
        try:
            self._pending.clear()
        except Exception:  # noqa: BLE001
            pass
        self._mark_state_dirty()
        if kind == "human" and self._cfg.human_mode_task == "cancel":
            self.clear_task()
            logger.info("brain: drive switched to human; task cancelled")
        elif kind == "human":
            logger.info("brain: drive switched to human; task paused (kept)")

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        """Start all components in the safe order (idempotent).

        Start order: bridge (no start) -> grabber -> localai (no start) ->
        reflex -> deliberation. A component whose ``start()`` raises is
        logged + skipped; the brain continues with what it has (partial
        failure is data, not a crash).
        """
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
            self._poller_stop.clear()
            self._started_order = []

        if _safe_start(self._grabber, "FrameGrab"):
            self._started_order.append(self._grabber)
        if _safe_start(self._reflex, "ReflexLoop"):
            self._started_order.append(self._reflex)
        if _safe_start(self._deliberation, "DeliberationLoop"):
            self._started_order.append(self._deliberation)
        # Last, so it is the first one stopped (it reads the grabber). Recording
        # is optional: _safe_start logs a failure and the brain starts without it.
        if _safe_start(self._recorder, "HumanDriveRecorder"):
            self._started_order.append(self._recorder)

        # Start the task-file poller (Q5/A5: the cross-process channel).
        self._start_task_poller()
        # Publish the live state (#210) when a file is configured.
        self._start_state_writer()

    def stop(self) -> None:
        """Stop all components in the reverse order (idempotent, never raises).

        Stop order (reverse of start): deliberation -> reflex (final
        ``drive 0 0``, unless drive is human) -> grabber -> localai.close(). The
        reflex loop's ``stop()`` sends one final ``drive 0 0`` (invariant 2) so
        the tank is never left coasting.
        """
        self._stop_event.set()  # unblock run() (A4: stop() is the exit path)
        self._stop_state_writer()
        with self._lock:
            if not self._started:
                self._stop_task_poller()
                return
            order = list(self._started_order)
            self._started = False
            self._started_order = []

        self._stop_task_poller()
        for comp in reversed(order):
            self._safe_stop(comp)
        # localai has no start(); close it (idempotent, never raises).
        if self._localai is not None:
            self._safe_stop(self._localai)

    @staticmethod
    def _safe_stop(comp: Any) -> None:
        try:
            stop = getattr(comp, "stop", None)
            if stop is not None:
                stop()
                return
            close = getattr(comp, "close", None)
            if close is not None:
                close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("brain: stopping %s failed: %s", type(comp).__name__, exc)

    def run(self, once: bool = False) -> None:
        """Block until ``stop()`` is called or SIGINT/SIGTERM arrives (A4).

        ``once=True`` (the A1/A8 ``--once`` smoke-test path): settle for one
        bounded cycle (one reflex idle tick + one deliberation tick if a task
        is set), then stop cleanly and return.
        """
        self._install_signal_handlers()
        if once:
            time.sleep(_ONCE_SETTLE_S)
            self.stop()
            return
        while not self._stop_event.is_set():
            self._stop_event.wait(0.2)

    # -- signals (A4: Brain owns SIGINT/SIGTERM) -------------------------
    def _install_signal_handlers(self) -> None:
        if self._signal_handlers_installed:
            return
        if threading.current_thread() is not threading.main_thread():
            return  # signal handlers can only be set in the main thread
        try:
            signal.signal(signal.SIGINT, self._on_signal)
            signal.signal(signal.SIGTERM, self._on_signal)
            self._signal_handlers_installed = True
        except (ValueError, OSError) as exc:
            logger.debug("brain: could not install signal handlers: %s", exc)

    def _on_signal(self, signum, frame) -> None:  # noqa: ANN001
        logger.info("brain: received signal %s — stopping", signum)
        self._stop_event.set()

    # -- task channel (invariant 3: the only way to change the goal) -----
    def set_task(self, task: str) -> None:
        """Set the current task (in-memory **and** task file, Q5)."""
        task = str(task)
        with self._task_lock:
            self._task_queue.set(task)
            self._last_written_task = task
            if self._cfg.task_file:
                write_task_file(self._cfg.task_file, task)

    def clear_task(self) -> None:
        """Clear the current task (in-memory **and** task file, Q5)."""
        with self._task_lock:
            self._task_queue.clear()
            self._last_written_task = None
            if self._cfg.task_file:
                write_task_file(self._cfg.task_file, None)

    @property
    def task_queue(self) -> TaskQueue:
        """The in-memory :class:`TaskQueue` (the deliberation loop's source)."""
        return self._task_queue

    # -- task-file poller (Q5/A5: the cross-process channel) -------------
    def _start_task_poller(self) -> None:
        if not self._cfg.task_file:
            return
        if self._task_poller is not None and self._task_poller.is_alive():
            return
        self._task_poller = threading.Thread(
            target=self._task_poll_loop, name="brain-task-poll", daemon=True
        )
        self._task_poller.start()

    def _stop_task_poller(self) -> None:
        self._poller_stop.set()
        t = self._task_poller
        self._task_poller = None
        if t is not None:
            t.join(timeout=2.0)

    def _task_poll_loop(self) -> None:
        while not self._poller_stop.is_set():
            try:
                self._poll_task_file_once()
            except Exception as exc:  # noqa: BLE001
                logger.debug("brain: task poll tick failed: %s", exc)
            self._poller_stop.wait(_TASK_POLL_S)

    def _poll_task_file_once(self) -> None:
        """One poller tick: read the task file and sync it, under the task lock."""
        with self._task_lock:
            self._sync_task_file()

    def _sync_task_file(self) -> None:
        """Bridge the task file into the in-memory TaskQueue (one tiny read).

        The file is the **external instruction** channel (Q5/A5): a *missing*
        or unreadable file means "no external instruction" (the in-memory task
        is left alone — so an in-process ``set_task`` is never clobbered by a
        stale/absent file); a file that explicitly carries ``task: null`` is an
        external **clear**; a file carrying a task string is an external **set**.
        Only updates the in-memory task when the file differs from the current
        in-memory value (a CLI/MCP write is picked up; a no-op is skipped).
        """
        if not self._cfg.task_file:
            return
        try:
            with open(self._cfg.task_file) as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return  # file missing / unreadable -> no external instruction
        if not isinstance(data, dict) or "task" not in data:
            return  # no task key -> no instruction
        file_task = data["task"]
        if file_task is None:
            # Explicit external clear (``brain_cli.py task clear``).
            if self._task_queue.current() is not None:
                self._task_queue.clear()
                self._last_written_task = None
            return
        if not isinstance(file_task, str) or not file_task.strip():
            return  # empty / non-string -> no instruction
        file_task = file_task.strip()
        if file_task != self._task_queue.current():
            self._task_queue.set(file_task)
            self._last_written_task = file_task

    # -- live state file (issue #210) -----------------------------------
    def _mark_state_dirty(self) -> None:
        """Ask the writer to publish soon. Lock-free (an Event); never raises."""
        try:
            self._state_dirty.set()
        except Exception:  # noqa: BLE001
            pass

    def _start_state_writer(self) -> None:
        if not self._cfg.brain_state_file:
            return
        if self._state_writer is not None and self._state_writer.is_alive():
            return
        self._state_stop.clear()
        self._state_writer = threading.Thread(
            target=self._state_write_loop, name="brain-state-write", daemon=True)
        self._state_writer.start()

    def _stop_state_writer(self) -> None:
        self._state_stop.set()
        t = self._state_writer
        self._state_writer = None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _state_write_loop(self) -> None:
        """Write the snapshot at most every ``_STATE_WRITE_S``, and soon after a change.

        Each pass waits for the dirty flag for up to ``_STATE_HEARTBEAT_S`` (the
        timeout is the heartbeat write, which keeps ``written_at`` fresh). A change
        wakes the pass at once. If the last write was less than ``_STATE_WRITE_S``
        ago, the pass waits out the rest of that interval, so a burst of changes
        costs at most one write per interval.
        """
        last = -1e9
        while not self._state_stop.is_set():
            self._state_dirty.wait(_STATE_HEARTBEAT_S)
            if self._state_stop.is_set():
                break
            gap = time.monotonic() - last
            if gap < _STATE_WRITE_S and self._state_stop.wait(_STATE_WRITE_S - gap):
                break
            # Clear before reading: a change that lands during the write sets the
            # flag again and is published on the next pass.
            self._state_dirty.clear()
            last = time.monotonic()
            self.write_state_now()

    def write_state_now(self) -> bool:
        """Write the live snapshot file now (no rate limit). Returns True on success.

        Uses the cached control modes (``peek``), so it does no bridge I/O and
        never waits on the reflex loop's bridge reads. Never raises: a failure is
        logged, at most once per ``_STATE_LOG_INTERVAL_S``.
        """
        path = self._cfg.brain_state_file
        if not path:
            return False
        try:
            write_live_state(path, self._snapshot(fresh_modes=False))
            return True
        except Exception as exc:  # noqa: BLE001 - publishing must never stop a loop
            self._state_write_errors += 1
            now = time.monotonic()
            if self._state_log_at is None or now - self._state_log_at >= _STATE_LOG_INTERVAL_S:
                self._state_log_at = now
                logger.warning(
                    "brain: could not write the live state file %s: %s (%d failed write(s))",
                    path, type(exc).__name__, self._state_write_errors)
            return False

    # -- observability (A3: Brain.state() is the MCP state() data source) -
    def state(self) -> dict:
        """Return the full brain state snapshot (A3).

        Shape (Q7): ``tank`` (full :class:`TankState` via
        :func:`read_tank_state`, Q6), ``task``, ``pending_action`` (the slot's
        action and its age, or None), ``last_vlm`` (the last VLM decision, or
        None), ``last_reflex``, ``last_deliberation``, ``modes`` (#195:
        drive/camera mode, maintenance, ``paused`` and ``paused_reason``,
        pan/tilt), ``liveness``, ``health`` (#210: loops running, last reflex
        tick), a ``config`` summary, and ``human_recording`` (#196: the
        recorder's counters, or ``{"enabled": false}``). ``modes`` reads the
        bridge (a short socket call, cached), so it is the live view. Never raises.
        """
        return self._snapshot(fresh_modes=True)

    def _snapshot(self, *, fresh_modes: bool) -> dict:
        """The snapshot. ``fresh_modes=False`` reads the cached modes (no bridge I/O)."""
        return {
            "tank": self._tank_state(),
            "task": self._task_queue.current(),
            "pending_action": self._pending_state(),
            "last_vlm": self._last_vlm(),
            "last_reflex": self._last_reflex(),
            "last_deliberation": self._last_deliberation(),
            "modes": self._modes_state(fresh=fresh_modes),
            "health": {
                "reflex_running": self._safe_get(self._reflex, "running"),
                "deliberation_running": self._safe_get(self._deliberation, "running"),
                "reflex_last_tick": self._safe_get(self._reflex, "last_tick_at"),
            },
            "liveness": {
                "reflex_ticks": self._safe_get(self._reflex, "ticks"),
                "reflex_stops_sent": self._safe_get(self._reflex, "stops_sent"),
                "deliberation_calls": self._safe_get(self._deliberation, "calls"),
                "deliberation_errors": self._safe_get(self._deliberation, "errors"),
                "deliberation_valid_actions": self._safe_get(
                    self._deliberation, "valid_actions"
                ),
                # issue #109: frame freshness (None = no frame yet).
                "frame_age_s": self._safe_call(self._grabber, "age_s"),
                "frame_frozen_s": self._safe_call(self._grabber, "frozen_s"),
            },
            "config": {
                "vlm_model": self._cfg.vlm_model,
                "detection_model": self._cfg.detection_model,
                "reflex_hz": self._cfg.reflex_hz,
                "deliberate_hz": self._cfg.deliberate_hz,
                "deliberate_frames": self._cfg.deliberate_frames,
                "pending_drive_ttl_s": self._cfg.pending_drive_ttl_s,
                "bridge_socket": self._cfg.bridge_socket,
                "state_file": self._cfg.state_file,
                "task_file": self._cfg.task_file,
                "brain_state_file": self._cfg.brain_state_file,
                "human_mode_task": self._cfg.human_mode_task,
                "record_human_drive": self._cfg.record_human_drive,
            },
            "human_recording": self._recording_state(),
        }

    def _pending_state(self) -> Optional[dict]:
        """The pending action and how long ago it was set (#210). Never raises."""
        try:
            action = self._pending.get()
        except Exception:  # noqa: BLE001
            return None
        if action is None:
            return None
        age = self._safe_call(self._pending, "age_s")  # #140: same clock as the TTL
        age = round(age, 3) if isinstance(age, (int, float)) else None
        return {"action": action, "age_s": age}

    def _last_vlm(self) -> Optional[dict]:
        """The last VLM decision (#210), or None. Never raises."""
        value = self._safe_get(self._deliberation, "last_decision")
        return value if isinstance(value, dict) else None

    def _recording_state(self) -> dict:
        """Human-drive recording counters (#196); ``enabled: false`` when off. Never raises."""
        if self._recorder is None:
            return {"enabled": False}
        try:
            return self._recorder.status()
        except Exception:  # noqa: BLE001
            return {"enabled": True, "error": "status unavailable"}

    def _modes_state(self, fresh: bool = True) -> dict:
        """The control modes and why the brain is paused (issue #195). Never raises.

        ``fresh=False`` returns the cached reading (``peek``), with no bridge I/O.
        """
        try:
            snap = self._modes.current() if fresh else self._modes.peek()
        except Exception:  # noqa: BLE001
            snap = None
        if snap is None:
            return {"readable": False, "drive": None, "camera": None,
                    "maintenance": False, "pan": None, "tilt": None,
                    "paused": True, "paused_reason": "no control-mode source",
                    "human_mode_task": self._cfg.human_mode_task}
        return {
            "readable": snap.readable,
            "drive": snap.drive,
            "camera": snap.camera,
            "maintenance": snap.maintenance,
            "pan": snap.pan,
            "tilt": snap.tilt,
            "paused": not snap.drive_ai,
            "paused_reason": snap.paused_reason,
            "human_mode_task": self._cfg.human_mode_task,
        }

    def _tank_state(self) -> Optional[dict]:
        try:
            state = (
                read_tank_state(self._cfg.state_file)
                if self._cfg.state_file
                else None
            )
        except Exception:  # noqa: BLE001
            return None
        return state.model_dump(mode="json") if state is not None else None

    def _last_reflex(self) -> Optional[dict]:
        try:
            return self._reflex.last_result if self._reflex is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _last_deliberation(self) -> dict:
        d = self._deliberation
        return {
            "calls": self._safe_get(d, "calls"),
            "errors": self._safe_get(d, "errors"),
            "valid_actions": self._safe_get(d, "valid_actions"),
        }

    @staticmethod
    def _safe_get(obj: Any, attr: str) -> Any:
        try:
            return getattr(obj, attr)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _safe_call(obj: Any, method: str) -> Any:
        """Call ``obj.method()`` if present, else ``None`` (issue #109)."""
        fn = getattr(obj, method, None) if obj is not None else None
        if not callable(fn):
            return None
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return None
