"""Deliberative System 2 — the slow thinker (issue #81, Phase 2 T5).

The deliberation loop is the *proposer*: at ``deliberate_hz`` (1 Hz,
configurable) it takes a short sequence of camera frames (A1: a real
multi-frame sequence so the VLM can infer motion), the current task/goal,
and the tank state (A3), asks the VLM (via the T2 ``LocalAIClient.chat()``)
for the next :class:`~brain.schemas.Action`, validates the reply with
Pydantic, and writes it into the thread-safe
:class:`~brain.pending_action.PendingAction` slot that the reflex loop (T4)
reads each tick.

Safety invariants enforced here:
  * **Invariant 1** (single writer) — the deliberation loop *never* talks to
    the bridge. It only writes to the pending-action slot; the reflex loop is
    the sole writer of drive commands.
  * **Never raises** (invariant 4) — a dead VLM, a missing frame, an empty
    task, or a malformed reply is *data*, not an exception: it is logged and
    the loop continues. A malformed reply, a VLM error, or a missing task or
    frame clears the pending slot (#101, #140), so a stale action does not
    keep the tank moving.
  * **A4** — a ``say`` field in the Action is *logged only* for now; TTS
    wiring lands with T10.
  * **Control modes (#195)** — while the bridge's drive mode is not ``ai``
    the loop makes **no VLM call** and clears the pending slot. A VLM answer
    that comes back after a mode change (the epoch moved, or drive is no
    longer ``ai``) is discarded, so returning to ``ai`` never resumes a stale
    proposal. While the camera mode is ``human`` the prompt says so and gives
    the current pan/tilt.

The VLM prompt is fully **configurable** (A2): ``deliberate_system_prompt``
and ``deliberate_user_prompt_template`` come from the config source
(``brain.yaml``), so the phrasing can be changed without touching code.

No IP addresses or model names in this module (A4): the model is read from
``BrainConfig.vlm_model`` by the injected client.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from pydantic import ValidationError

from .config import DEFAULT_SYSTEM_PROMPT, DEFAULT_USER_PROMPT_TEMPLATE
from .control_modes import parse_control_state
from .reflex import frame_to_b64
from .schemas import Action, TankState

__all__ = [
    "DEFAULT_SYSTEM_PROMPT",
    "DEFAULT_USER_PROMPT_TEMPLATE",
    "build_vlm_prompt",
    "format_state",
    "read_state_file",
    "read_tank_state",
    "DeliberationLoop",
]

logger = logging.getLogger("brain.deliberate")

# issue #140 (fix 1): minimum seconds between two "decision too old" log lines.
_STALE_LOG_EVERY_S = 5.0

# The default prompts (``DEFAULT_SYSTEM_PROMPT`` /
# ``DEFAULT_USER_PROMPT_TEMPLATE``) live in ``brain.config`` — the single
# config source (D10/D19) — so the loop and the config agree and the
# phrasing stays editable in ``brain.yaml`` without a code edit (A2).


def format_state(state: Optional[TankState]) -> str:
    """Render a :class:`TankState` as a compact, prompt-friendly string (A3).

    Only the fields that are present are included; an unknown/empty state
    renders as ``"unknown"`` so the VLM is never fed a misleading value.
    Never raises.
    """
    if state is None:
        return "unknown"
    parts = []
    if state.battery_v is not None:
        parts.append(f"battery_v={state.battery_v}")
    if state.speed is not None:
        parts.append(f"speed={state.speed}")
    if state.steer is not None:
        parts.append(f"steer={state.steer}")
    if state.pan is not None:
        parts.append(f"pan={state.pan}")
    if state.tilt is not None:
        parts.append(f"tilt={state.tilt}")
    if state.net_mode:
        parts.append(f"net_mode={state.net_mode}")
    if state.watchdog_fired:
        parts.append("watchdog_fired=true")
    if not state.link_up:
        parts.append("link_down")
    return ", ".join(parts) if parts else "unknown"


def build_vlm_prompt(
    task: str,
    state: Optional[TankState] = None,
    *,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    user_prompt_template: str = DEFAULT_USER_PROMPT_TEMPLATE,
    frame_age_s: Optional[float] = None,
    camera_human: Optional[Mapping[str, Any]] = None,
) -> list:
    """Build the ``[system, user]`` message list for the VLM call (A2/A3).

    ``task`` is the current goal; ``state`` is the tank state (rendered via
    :func:`format_state`); ``frame_age_s`` (issue #109) is the age of the
    newest *distinct* camera frame in seconds (``None`` = no frame yet) so
    the VLM can see how old its view is and does not infer motion from a
    frozen stream. All prompt strings are configurable so the phrasing can
    change without a code edit. The user message carries the task + state +
    frame age text; the T2 client appends the image parts to it.

    ``camera_human`` (issue #195): when given (a mapping with the current
    ``pan`` / ``tilt``, or ``None`` values), a fixed note is appended to the
    user message saying a human controls the camera, not the model, and giving
    the current pan/tilt. It is appended after the template, so it also applies
    to a custom template that has no placeholder for it.
    Never raises.
    """
    state_str = format_state(state)
    if frame_age_s is None:
        frame_age_str = "unknown (no frame received yet)"
    else:
        frame_age_str = f"{frame_age_s:.1f} s"
    try:
        user_text = user_prompt_template.format(
            task=task, state=state_str, frame_age=frame_age_str
        )
    except (KeyError, IndexError, ValueError) as exc:
        # A bad template must not kill the loop: fall back to a safe prompt.
        logger.warning("deliberate: bad user prompt template (%s); using fallback", exc)
        user_text = (
            f"Current task: {task}\nTank state: {state_str}\n"
            f"Newest frame age: {frame_age_str}"
        )
    if camera_human is not None:
        user_text = f"{user_text}\n{_camera_human_note(camera_human)}"
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_text},
    ]


def _camera_human_note(camera_human: Mapping[str, Any]) -> str:
    """The prompt note for a human-controlled camera (issue #195). Never raises."""
    pan = camera_human.get("pan")
    tilt = camera_human.get("tilt")
    pan_str = "unknown" if pan is None else str(pan)
    tilt_str = "unknown" if tilt is None else str(tilt)
    return (
        "Camera control: a human operator controls the camera, not you. "
        f"Current pan={pan_str}, tilt={tilt_str}. "
        "Do not propose pan or tilt: leave them null and decide the drive only."
    )


def read_state_file(path: Any) -> Optional[TankState]:
    """Load the bridge's tank-state file into a :class:`TankState` (A3).

    Missing file, unreadable file, bad JSON, or a non-dict payload all return
    ``None`` (the loop proceeds with an "unknown" state rather than crashing).
    Extra keys in the file are dropped (``TankState`` is ``extra="forbid"``).
    Never raises.
    """
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        valid = set(TankState.model_fields)
        filtered = {k: v for k, v in data.items() if k in valid}
        return TankState.model_validate(filtered)
    except Exception as exc:  # noqa: BLE001 - the loop must never crash on state
        logger.debug("deliberate: could not read state file %r (%s)", path, exc)
        return None


# The bridge's state file nests the ESP's state broadcast under ``last_state``
# (issue #33 StateStore._on_state). The mapping from that nested broadcast to
# the flat :class:`TankState` fields (``battery`` -> ``battery_v``).
_STATE_KEY_MAP = {
    "battery": "battery_v",
    "speed": "speed",
    "steer": "steer",
    "pan": "pan",
    "tilt": "tilt",
    "net_mode": "net_mode",
    "net_ip": "net_ip",
}


def read_tank_state(path: Any) -> Optional[TankState]:
    """Robustly load the bridge's tank-state file into a :class:`TankState`.

    Unlike :func:`read_state_file` (which only reads top-level keys), this
    also reads the **nested ``last_state``** broadcast the bridge stores
    (issue #82, Q6/A6): the bridge writes ``link_up`` / ``watchdog_fired`` /
    ``updated_at`` at the top level but ``battery`` / ``speed`` / ``steer`` /
    ``pan`` / ``tilt`` / ``net_mode`` / ``net_ip`` under ``last_state``.

    Precedence per field: top-level wins (it is the bridge's own summary);
    the nested broadcast fills in whatever is missing. Missing file,
    unreadable file, bad JSON, or a non-dict payload all return ``None``.
    Never raises.
    """
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        nested = data.get("last_state")
        if not isinstance(nested, dict):
            nested = {}
        # Merge: nested broadcast first, then top-level overrides (top-level wins).
        merged: dict = {}
        for k, v in nested.items():
            if k in _STATE_KEY_MAP:
                merged[_STATE_KEY_MAP[k]] = v
        for k, v in data.items():
            if k in TankState.model_fields:
                merged[k] = v
        valid = set(TankState.model_fields)
        filtered = {k: v for k, v in merged.items() if k in valid}
        return TankState.model_validate(filtered)
    except Exception as exc:  # noqa: BLE001 - the loop must never crash on state
        logger.debug("deliberate: could not read tank state %r (%s)", path, exc)
        return None


class DeliberationLoop:
    """Run the VLM at ``hz``: frames + task + state -> proposed :class:`Action`.

    Each tick:
      1. ``task = task_queue.current()`` — **no task -> sleep, no VLM call**
         (don't burn tokens idle).
      2. ``frames = grabber.read_sequence(n)`` — **0 frames -> clear the
         pending slot and skip** (#140: a camera dropout must not leave a
         drive that resumes when frames return).
      3. ``state = read_state_file(state_file)`` (A3).
      4. ``messages = build_vlm_prompt(task, state)`` (A2: configurable).
      5. ``localai.chat(messages, images_b64=[...], task=task)``.
      6. ``res["ok"]`` False -> **log + clear the pending slot** (never raises).
      7. ``Action.model_validate_json(res["raw"])`` -> **ValidationError ->
         log + clear the pending slot** (#101).
      6b. decision age (#140) = latency + the frame age at capture. Above
         ``max_decision_age_s`` -> **drop: clear the slot, record it** (never set).
      8. success -> ``pending_action.set(action.model_dump())``.

    ``start()`` / ``stop()`` are idempotent. The loop never raises and never
    touches the bridge (invariant 1 — the reflex loop is the sole writer).
    """

    def __init__(
        self,
        grabber: Any,
        localai: Any,
        pending_action: Any,
        task_queue: Any,
        state_file: Optional[str] = None,
        *,
        hz: int = 1,
        frames: int = 4,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        user_prompt_template: str = DEFAULT_USER_PROMPT_TEMPLATE,
        max_frame_age_s: float = 2.5,
        max_decision_age_s: float = 15.0,
        modes: Any = None,
        on_decision: Optional[Callable[[], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._grabber = grabber
        self._localai = localai
        self._pending = pending_action
        self._task_queue = task_queue
        self._state_file = state_file
        self._hz = max(1, int(hz))
        self._frames = max(1, int(frames))
        self._system_prompt = system_prompt
        self._user_template = user_prompt_template
        # issue #109: skip the VLM call when the newest distinct frame is
        # older than this (a frozen camera must not drive a motion decision).
        self._max_frame_age_s = max(0.0, float(max_frame_age_s))
        # issue #140 (fix 1): a proposal whose decision age (VLM latency + the
        # frame age at capture) exceeds this is dropped, and the slot is cleared.
        self._max_decision_age_s = max(0.0, float(max_decision_age_s))
        # Injected clock: VLM latency and the drop-log rate limit (tests use a fake).
        self._clock = clock
        self._last_stale_log: Optional[float] = None
        # #195: a ControlModeMonitor (or None = no mode gate, unit-test use).
        self._modes = modes
        # #210: called (no arguments, no lock held) after each VLM decision is
        # recorded, so the brain can publish its state soon. Must not block.
        self._on_decision = on_decision
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        # #210: the last VLM decision, for Brain.state(). Replaced whole under
        # _decision_lock, never mutated.
        self._decision_lock = threading.Lock()
        self._last_decision: Optional[dict] = None
        # Observability counters (the data log / T7 will use these later).
        self.calls = 0
        self.errors = 0
        self.valid_actions = 0

    # -- lifecycle ----------------------------------------------------------
    @property
    def running(self) -> bool:
        """True while the loop thread is alive (issue #210 health)."""
        t = self._thread
        return t is not None and t.is_alive()

    @property
    def last_decision(self) -> Optional[dict]:
        """The last VLM decision as a dict, or ``None`` before the first call.

        Keys: ``at`` (epoch s), ``ok``, ``latency_s``, ``action`` (the proposed
        Action dict, or None), ``reason`` (the VLM's reason, cut short), ``error``
        (a short message, or None). Thread-safe; returns a copy.
        """
        with self._decision_lock:
            d = self._last_decision
        return dict(d) if d is not None else None

    def _record_decision(self, *, latency_s: float, ok: bool,
                         action: Optional[dict] = None, error: Optional[str] = None) -> None:
        """Store the decision for ``last_decision`` and notify. Never raises."""
        reason = str(action.get("reason") or "")[:300] if action is not None else None
        entry = {
            "at": time.time(),
            "ok": ok,
            "latency_s": round(max(0.0, float(latency_s)), 3),
            "action": action,
            "reason": reason,
            "error": (str(error)[:160] if error else None),
        }
        with self._decision_lock:
            self._last_decision = entry
        cb = self._on_decision
        if cb is not None:
            try:
                cb()
            except Exception as exc:  # noqa: BLE001 - publishing must not break the loop
                logger.debug("deliberate: on_decision failed: %s", exc)
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="deliberation-loop", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            t = self._thread
            self._thread = None
        if t is not None:
            t.join(timeout=2.0)

    # -- internals ----------------------------------------------------------
    def _current_task(self) -> Optional[str]:
        try:
            task = self._task_queue.current()
        except Exception:
            return None
        if isinstance(task, str) and task.strip():
            return task.strip()
        return None

    def _read_frames(self) -> list:
        try:
            frames = self._grabber.read_sequence(self._frames)
        except Exception as exc:  # noqa: BLE001
            logger.warning("deliberate: grabber.read_sequence failed: %s", exc)
            return []
        if not isinstance(frames, (list, tuple)):
            return []
        return list(frames)

    def _frame_age_s(self) -> Optional[float]:
        """Age of the newest *distinct* frame (issue #109), or ``None``.

        Prefers ``grabber.frozen_s()`` (seconds since the last frame whose
        content changed); falls back to ``grabber.age_s()`` for grabbers
        without frozen-detection (fakes / older sources). ``None`` when the
        grabber has no frame information (the VLM is still called -- the
        freshness guard in FrameGrab already returned no frames in that case,
        or the grabber is a fake that cannot report age).
        Never raises.
        """
        try:
            frozen = getattr(self._grabber, "frozen_s", None)
            if callable(frozen):
                return frozen()
        except Exception:  # noqa: BLE001
            pass
        try:
            age = getattr(self._grabber, "age_s", None)
            if callable(age):
                return age()
        except Exception:  # noqa: BLE001
            pass
        return None

    def _clear_pending(self) -> None:
        """Clear the pending slot (issue #101) — a stale action must not keep
        the tank moving once the task is done or the VLM stops producing a
        valid action. Never raises (a failing clear must not kill the loop).
        """
        try:
            self._pending.clear()
        except Exception:  # noqa: BLE001
            pass

    def _drop_stale_decision(self, *, latency_s: float, decision_age_s: float) -> None:
        """Drop a too-old proposal: clear the slot and record why (issue #140, fix 1).

        The info log is rate-limited (one line per 5 s). Never raises.
        """
        msg = f"decision too old ({decision_age_s:.1f} s)"
        self._clear_pending()
        now = self._clock()
        if self._last_stale_log is None or now - self._last_stale_log >= _STALE_LOG_EVERY_S:
            self._last_stale_log = now
            logger.info("deliberate: %s > max_decision_age_s=%.1f; dropped the VLM "
                        "proposal", msg, self._max_decision_age_s)
        self._record_decision(latency_s=latency_s, ok=False, error=msg)

    def _mode_snapshot(self) -> Any:
        """The current control-mode snapshot, or ``None`` with no monitor wired.

        A failing monitor counts as paused (returns a paused stub).
        """
        if self._modes is None:
            return None
        try:
            return self._modes.current()
        except Exception:  # noqa: BLE001
            return parse_control_state(None)

    def _tick(self) -> None:
        # 0) control modes (#195): drive not ai => no VLM call, pending cleared.
        snap = self._mode_snapshot()
        if snap is not None and not snap.drive_ai:
            self._clear_pending()
            return

        # 1) task — no task, don't burn tokens.
        task = self._current_task()
        if task is None:
            # #101: the task is done (or never set) — clear the pending slot
            # so a stale drive/pan/tilt does not keep the tank moving (the
            # reflex loop then idles to ``drive 0 0``).
            self._clear_pending()
            return

        # 2) frames — a real sequence (A1); empty -> skip. #140: clear the
        #    pending slot too, so a drive from before a camera dropout does not
        #    resume when frames come back before a new VLM decision.
        frames = self._read_frames()
        if not frames:
            self._clear_pending()
            return

        # 2b) issue #109: frame age. The grabber knows how long the newest
        #     *distinct* frame is (frozen_s()); a frozen stream must not drive
        #     a "motion" decision — skip the VLM call (and clear the pending
        #     slot so a stale action does not keep the tank moving).
        frame_age_s = self._frame_age_s()
        if frame_age_s is not None and frame_age_s > self._max_frame_age_s:
            logger.warning(
                "deliberate: newest frame is %.1f s old (> max_frame_age_s=%.1f); "
                "skipping VLM call (frozen/stale view)",
                frame_age_s, self._max_frame_age_s,
            )
            self._clear_pending()
            return

        # 3) tank state (A3) — None is fine (renders as "unknown").
        #    read_tank_state also reads the nested last_state broadcast
        #    (issue #82, Q6/A6) so the VLM sees the real tank state.
        state = read_tank_state(self._state_file) if self._state_file else None

        # 4) prompt (A2: configurable) — carries the frame age (issue #109)
        #    and, while the camera is human, the note + pan/tilt (issue #195).
        camera_human = None
        if snap is not None and not snap.camera_ai:
            camera_human = {"pan": snap.pan, "tilt": snap.tilt}
        messages = build_vlm_prompt(
            task, state,
            system_prompt=self._system_prompt,
            user_prompt_template=self._user_template,
            frame_age_s=frame_age_s,
            camera_human=camera_human,
        )

        # 5) VLM call (the T2 client applies timeouts.chat_s internally).
        images_b64 = [b for b in (frame_to_b64(f) for f in frames) if b is not None]
        if not images_b64:
            logger.warning("deliberate: no encodable frames; skipping VLM call")
            self._clear_pending()  # #140: no usable frame -> no stale drive
            return
        t_call = self._clock()
        res = self._localai.chat(messages, images_b64=images_b64, task=task)
        latency_s = self._clock() - t_call
        self.calls += 1
        # #195: the mode may have changed during the call. Drop the answer if
        # drive is no longer ai or the session changed (epoch), so a stale
        # proposal never reaches the slot.
        if snap is not None and not self._still_same_ai_session(snap):
            logger.info("deliberate: control mode changed during the VLM call; "
                        "discarding its answer")
            self._clear_pending()
            return
        if not isinstance(res, Mapping) or not res.get("ok"):
            self.errors += 1
            err = res.get("error") if isinstance(res, Mapping) else "no result"
            logger.warning("deliberate: VLM call failed: %s", err)
            self._record_decision(latency_s=latency_s, ok=False,
                                  error=f"VLM call failed: {err}")
            # #101: the VLM is down — a stale action must not keep the tank
            # moving. Clear the slot; the reflex loop idles to ``drive 0 0``.
            self._clear_pending()
            return

        # 6) validate — malformed reply is logged + ignored (slot unchanged).
        raw = res.get("raw", "")
        try:
            action = Action.model_validate_json(raw)
        except (ValidationError, ValueError) as exc:
            self.errors += 1
            logger.warning(
                "deliberate: malformed VLM reply ignored: %s (raw=%r)", exc, raw[:200]
            )
            self._record_decision(latency_s=latency_s, ok=False, error="malformed VLM reply")
            # #101: no valid action this tick — clear any stale action so the
            # tank stops rather than coasting on the last proposal.
            self._clear_pending()
            return

        # 6b) issue #140 (fix 1): decision age = VLM latency + the age of the
        #     frames the proposal was based on (frame_age_s, read in step 2b).
        #     Unknown frame age -> latency alone. A too-old proposal of any kind
        #     (drive, pan, tilt, stop) is dropped: the slot is cleared, so the
        #     reflex loop idles. Pan/tilt get the same check: a late camera move
        #     is as stale as a late drive.
        decision_age_s = latency_s + (frame_age_s or 0.0)
        if decision_age_s > self._max_decision_age_s:
            self._drop_stale_decision(latency_s=latency_s, decision_age_s=decision_age_s)
            return

        # 7) write to the pending slot (latest deliberation wins).
        action_dict = action.model_dump()
        self._pending.set(action_dict)
        self.valid_actions += 1
        self._record_decision(latency_s=latency_s, ok=True, action=action_dict)

        # 8) A4: a `say` field is logged only for now (TTS lands with T10).
        if action.say:
            logger.info("deliberate: VLM says: %s", action.say)

    def _still_same_ai_session(self, before: Any) -> bool:
        """True when the drive mode is still ``ai`` in the same session as ``before``."""
        after = self._mode_snapshot()
        return (
            after is not None
            and after.drive_ai
            and after.epoch == before.epoch
        )

    def _loop(self) -> None:
        period = 1.0 / self._hz
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
                logger.error("deliberate: tick raised (suppressed): %s", exc)
            elapsed = time.monotonic() - t0
            self._stop.wait(max(0.001, period - elapsed))
