"""Optional recording of human driving (issue #196, decision A10: default off).

While ``record_human_drive`` is on **and** the bridge drive mode is ``human``,
the brain (which is otherwise paused, #195) stores training data: one camera
frame plus the human's speed/steer/pan/tilt at ``record_human_hz``.

Files (under ``data_log_dir``, next to the AI data log):

* ``human_drive.jsonl`` — one :class:`~brain.schemas.HumanDriveSample` per line.
* ``human_drive_frames/<name>.jpg`` — the frame that line refers to (JPEG,
  at most ``RECORD_FRAME_MAX_WIDTH`` px wide, quality ``RECORD_JPEG_QUALITY``).
  The directory is mode 0700 and the files are mode 0600 (camera frames are
  private; the parent ``data_log_dir`` is left as it is).

Sampling rule (documented in docs/ai-control.md): a tick is **kept** only if
the ESP reports a non-zero ``speed`` or ``steer``, or the camera pan/tilt
differs from the previous human tick. Idle ticks are skipped and cost nothing.
The first human tick after a switch counts as "no change".

Label freshness: ``speed``/``steer`` come from the bridge's ``last_state``, which
lags the ESP by up to about 1 s and is not cleared when the link drops. So
nothing is recorded while the bridge reports ``link_up: false``, and nothing is
recorded for ``_SETTLE_S`` after the recorder first sees drive ``human``, or
after the link comes back up (the AI's last speed is still in ``last_state``
then).

Safety and cost rules:

* **Read-only.** The recorder has no bridge handle. It reads the control
  modes (``ControlModeMonitor``, one ``state`` read, shared with the loops) and
  writes files. It never sends a command and never calls the VLM.
* **Never raises, never blocks the brain.** A failed write, a missing frame,
  an encode error or a failed free-space check is counted and logged at a
  rate-limited level. After a write error recording backs off for
  ``_BACKOFF_S``. ``start()`` makes one pass over the existing files to count
  their bytes (linear in the number of frames, done outside the lock); it does
  not hold up the brain on a lock.
* **Bounded.** The total size of the JSONL file plus the frames is kept under
  ``record_human_max_mb``. At the limit the recorder stops (no rotation,
  nothing deleted) and logs once. Free space on the filesystem is also checked
  (every ``_SPACE_CHECK_S``): below ``record_human_min_free_mb`` recording
  pauses and resumes by itself when space is back.
* **Stops on a mode change.** Each tick re-reads the mode, so the first tick
  after drive leaves ``human`` writes nothing. ``stop()`` ends the thread.

Locking: ``self._lock`` guards the counters and flags. It is never held while
logging through ``_log_rate`` or calling a method that takes it, and never
held across file I/O or a bridge read.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from .schemas import HumanDriveSample

__all__ = [
    "HumanDriveRecorder",
    "JSONL_NAME",
    "FRAMES_DIR_NAME",
    "RECORD_FRAME_MAX_WIDTH",
    "RECORD_JPEG_QUALITY",
    "keep_sample",
]

logger = logging.getLogger("brain.human_record")

JSONL_NAME = "human_drive.jsonl"
FRAMES_DIR_NAME = "human_drive_frames"

# Frames are stored small so the SD card fills slowly. A camera frame wider
# than this is scaled down (aspect kept). The size per frame is not measured on
# the Pi yet; the size limit (record_human_max_mb) is what bounds the disk use.
RECORD_FRAME_MAX_WIDTH = 480
RECORD_JPEG_QUALITY = 75

# Repeated failures are logged at most this often (a dead camera or a full
# disk would otherwise log every tick).
_LOG_INTERVAL_S = 60.0
# After a write error, skip recording for this long (no re-encode, no retry).
_BACKOFF_S = 30.0
# How often the free space on the filesystem is measured (cached in between).
_SPACE_CHECK_S = 10.0
# Samples are not recorded for this long after drive first reads ``human``.
_SETTLE_S = 1.0
_MB = 1024 * 1024
_PRIVATE_DIR = 0o700
_PRIVATE_FILE = 0o600


def keep_sample(
    speed: Optional[int],
    steer: Optional[int],
    pan_tilt: Tuple[Optional[int], Optional[int]],
    prev_pan_tilt: Optional[Tuple[Optional[int], Optional[int]]],
) -> bool:
    """The sampling rule (pure). True when the tick is worth recording.

    Kept if the tank is moving (``speed`` or ``steer`` non-zero), or the camera
    moved since the previous human tick (``pan_tilt`` differs from
    ``prev_pan_tilt``; ``None`` means no previous human tick, so no move).
    """
    if (speed or 0) != 0 or (steer or 0) != 0:
        return True
    if prev_pan_tilt is None:
        return False
    return pan_tilt != prev_pan_tilt


def _default_free_bytes(path: Path) -> int:
    """Free bytes on the filesystem holding ``path`` (or its nearest existing parent)."""
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


class HumanDriveRecorder:
    """Records human-driven samples on its own daemon thread (issue #196).

    Parameters
    ----------
    grabber:
        Object with ``read_latest()`` (a fresh frame or ``None``), e.g. FrameGrab.
    modes:
        Object with ``current()`` returning a ``ControlSnapshot``, e.g.
        ``ControlModeMonitor``.
    data_dir:
        Directory for ``human_drive.jsonl`` and ``human_drive_frames/``
        (``data_log_dir``).
    hz:
        Samples per second while recording (``record_human_hz``).
    max_mb:
        Size limit for the JSONL file plus the frames (``record_human_max_mb``).
    min_free_mb:
        Recording pauses while the filesystem has less free space (``record_human_min_free_mb``).
    enabled:
        ``record_human_drive``. When False, :meth:`start` does nothing and
        :meth:`tick` returns ``False``.
    clock:
        Monotonic clock for the back-off, settle, space-check and log intervals
        (injectable for tests).
    disk_free:
        ``disk_free(path) -> free bytes``; defaults to ``shutil.disk_usage``.
    """

    def __init__(
        self,
        grabber: Any,
        modes: Any,
        data_dir: str | Path,
        *,
        hz: float = 2.0,
        max_mb: int = 500,
        min_free_mb: int = 200,
        enabled: bool = False,
        clock: Callable[[], float] = time.monotonic,
        disk_free: Optional[Callable[[Path], int]] = None,
    ) -> None:
        self._grabber = grabber
        self._modes = modes
        self._dir = Path(data_dir)
        self._jsonl = self._dir / JSONL_NAME
        self._frames_dir = self._dir / FRAMES_DIR_NAME
        self._period_s = 1.0 / max(0.01, float(hz))
        self._max_bytes = max(1, int(max_mb)) * _MB
        self._min_free_bytes = max(0, int(min_free_mb)) * _MB
        self._enabled = bool(enabled)
        self._clock = clock
        self._disk_free = disk_free if disk_free is not None else _default_free_bytes

        self._lock = threading.Lock()  # guards the fields below; see module docstring
        self._bytes = 0
        self._scanned = False
        self._full = False
        self._recording = False
        self._samples = 0
        self._skipped_idle = 0
        self._skipped_no_frame = 0
        self._skipped_link_down = 0
        self._skipped_settling = 0
        self._skipped_low_space = 0
        self._skipped_backoff = 0
        self._write_errors = 0
        self._backoff_until: Optional[float] = None
        self._low_space = False
        self._space_checked_at: Optional[float] = None
        self._human_since: Optional[float] = None
        self._prev_pan_tilt: Optional[Tuple[Optional[int], Optional[int]]] = None
        self._last_log: dict = {}

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        """Start the sampling thread (idempotent; no-op when disabled).

        Never blocks on the lock while doing file I/O: the one-time size scan
        runs with no lock held (it may log, and logging takes the lock).
        """
        if not self._enabled:
            return
        with self._lock:
            if self._thread_alive():
                return
            need_scan = not self._scanned
        if need_scan:
            total = self._scan_bytes()
            with self._lock:
                if not self._scanned:
                    self._bytes = total
                    self._scanned = True
        with self._lock:
            if self._thread_alive():  # another start() won the race
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="human-drive-record", daemon=True)
            self._thread.start()

    def _thread_alive(self) -> bool:
        """Caller holds ``self._lock``."""
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        """Stop the sampling thread and wait for it (idempotent, never raises)."""
        self._stop.set()
        with self._lock:
            t = self._thread
            self._thread = None
            self._recording = False
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop.wait(self._period_s):
            self.tick()

    # -- one sample -------------------------------------------------------
    def tick(self) -> bool:
        """Take at most one sample. Returns True when a sample was written.

        Never raises. Called by the thread, or directly by tests.
        """
        try:
            return self._tick()
        except Exception as exc:  # noqa: BLE001 - recording must never crash the brain
            self._log_rate("tick", "human-drive recording: tick failed: %s", _short(exc))
            return False

    def _tick(self) -> bool:
        if not self._enabled:
            return False
        now = self._clock()
        with self._lock:
            if self._full:
                return False

        # The mode is read before the back-off check, so a human -> ai -> human
        # toggle during a back-off still resets the settle window (#196 follow-up).
        snap = self._read_modes()
        if snap is None or not snap.drive_human:
            # Not human (or unreadable): record nothing, and forget the camera
            # position and the settle clock, so the next human session starts fresh.
            with self._lock:
                self._recording = False
            self._human_since = None
            self._prev_pan_tilt = None
            return False
        with self._lock:
            self._recording = True

        pan_tilt = (snap.pan, snap.tilt)
        if not snap.link_up:
            # speed/steer in last_state are stale without a link: record nothing.
            # The settle window restarts once the link is back (#196 follow-up):
            # last_state can lag the flap by about a second.
            self._prev_pan_tilt = None
            self._human_since = None
            with self._lock:
                self._skipped_link_down += 1
            return False
        if self._human_since is None:
            self._human_since = now
        if now - self._human_since < _SETTLE_S:
            # The AI's last speed may still be in last_state: wait it out.
            self._prev_pan_tilt = pan_tilt
            with self._lock:
                self._skipped_settling += 1
            return False
        with self._lock:
            if self._backoff_until is not None and now < self._backoff_until:
                self._skipped_backoff += 1
                return False
        if not self._space_ok(now):
            with self._lock:
                self._skipped_low_space += 1
            return False

        prev = self._prev_pan_tilt
        self._prev_pan_tilt = pan_tilt
        if not keep_sample(snap.speed, snap.steer, pan_tilt, prev):
            with self._lock:
                self._skipped_idle += 1
            return False

        frame = self._read_frame()
        if frame is None:
            with self._lock:
                self._skipped_no_frame += 1
            self._log_rate("no-frame", "human-drive recording: no fresh camera frame; skipping")
            return False

        jpeg = self._encode(frame)
        if jpeg is None:
            self._log_rate("encode", "human-drive recording: could not encode the frame; skipping")
            return False

        name = self._new_frame_name()
        try:
            sample = HumanDriveSample(
                ts=datetime.now(timezone.utc),
                frame=name,
                speed=snap.speed,
                steer=snap.steer,
                pan=snap.pan,
                tilt=snap.tilt,
                drive_mode=snap.drive or "human",
                camera_mode=snap.camera,
                maintenance=snap.maintenance,
            )
        except ValueError as exc:  # pydantic ValidationError is a ValueError
            self._log_rate("invalid", "human-drive recording: state out of range, sample skipped: %s",
                           _short(exc))
            return False
        return self._write(sample, jpeg, now)

    def _read_modes(self):
        try:
            return self._modes.current()
        except Exception:  # noqa: BLE001
            return None

    def _read_frame(self):
        try:
            return self._grabber.read_latest()
        except Exception as exc:  # noqa: BLE001
            self._log_rate("grab", "human-drive recording: frame grab failed: %s", _short(exc))
            return None

    # -- free space -------------------------------------------------------
    def _space_ok(self, now: float) -> bool:
        """True unless the filesystem is below the floor. Measured every ``_SPACE_CHECK_S``.

        An unmeasurable filesystem counts as "ok": the write path has its own
        back-off if the disk is really full. Logs each pause and resume once.
        """
        with self._lock:
            checked = self._space_checked_at
            if checked is not None and now - checked < _SPACE_CHECK_S:
                return not self._low_space
        free = self._free_bytes()
        low = free is not None and free < self._min_free_bytes
        with self._lock:
            was_low = self._low_space
            self._low_space = low
            self._space_checked_at = now
        if low and not was_low:
            logger.warning("human-drive recording: paused, %d MB free is below "
                           "record_human_min_free_mb (%d MB); resumes automatically",
                           free // _MB, self._min_free_bytes // _MB)
        elif was_low and not low:
            logger.warning("human-drive recording: resumed, free space is back above "
                           "record_human_min_free_mb (%d MB)", self._min_free_bytes // _MB)
        return not low

    def _free_bytes(self) -> Optional[int]:
        try:
            return int(self._disk_free(self._dir))
        except Exception as exc:  # noqa: BLE001
            self._log_rate("space", "human-drive recording: could not read free space: %s",
                           _short(exc))
            return None

    # -- encoding ---------------------------------------------------------
    @staticmethod
    def _encode(frame: Any) -> Optional[bytes]:
        """JPEG bytes for ``frame`` (bytes pass through). None on failure. Never raises."""
        if isinstance(frame, (bytes, bytearray)):
            return bytes(frame)
        try:
            import cv2  # lazy: the module must import without cv2

            img = frame
            h, w = img.shape[:2]
            if w > RECORD_FRAME_MAX_WIDTH:
                new_h = max(1, int(round(h * RECORD_FRAME_MAX_WIDTH / w)))
                img = cv2.resize(img, (RECORD_FRAME_MAX_WIDTH, new_h),
                                 interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", img,
                                   [int(cv2.IMWRITE_JPEG_QUALITY), RECORD_JPEG_QUALITY])
            if not ok:
                return None
            return buf.tobytes()
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _new_frame_name() -> str:
        ms = int(time.time() * 1000)
        return f"{ms:013d}-{secrets.token_hex(4)}.jpg"

    # -- writing ----------------------------------------------------------
    def _write(self, sample: HumanDriveSample, jpeg: bytes, now: float) -> bool:
        """Store the frame, then append its JSONL line. Size-checked. Never raises."""
        line = (sample.model_dump_json() + "\n").encode("utf-8")
        need = len(jpeg) + len(line)
        hit_limit = False
        with self._lock:
            if self._full:
                return False
            if self._bytes + need > self._max_bytes:
                self._full = True
                self._recording = False
                hit_limit = True
        if hit_limit:
            logger.warning(
                "human-drive recording: size limit reached (%d MB, record_human_max_mb); "
                "recording stopped. Clear %s or raise the limit and restart the brain.",
                self._max_bytes // _MB, self._dir)
            return False

        final = self._frames_dir / sample.frame
        tmp = self._frames_dir / (sample.frame + ".tmp")
        try:
            self._ensure_frames_dir()
            _write_private(tmp, jpeg)
            os.replace(tmp, final)  # a half-written JPEG is never referenced
            fd = os.open(self._jsonl, os.O_WRONLY | os.O_APPEND | os.O_CREAT, _PRIVATE_FILE)
            try:
                os.fchmod(fd, _PRIVATE_FILE)  # also fixes a file created with wider modes
                written = os.write(fd, line)  # one write per line
            finally:
                os.close(fd)
            if written != len(line):
                raise OSError(f"short write to {JSONL_NAME}: {written} of {len(line)} bytes")
        except OSError as exc:
            _unlink_quiet(tmp)
            _unlink_quiet(final)
            with self._lock:
                self._write_errors += 1
                self._backoff_until = now + _BACKOFF_S
            self._log_rate("write", "human-drive recording: write failed (%s); sample dropped, "
                           "backing off %d s", _short(exc), int(_BACKOFF_S))
            return False

        with self._lock:
            self._bytes += need
            self._samples += 1
        return True

    def _ensure_frames_dir(self) -> None:
        """Create ``human_drive_frames/`` as 0700, and tighten it if it is wider."""
        self._frames_dir.mkdir(mode=_PRIVATE_DIR, parents=True, exist_ok=True)
        if stat.S_IMODE(os.stat(self._frames_dir).st_mode) & 0o077:
            os.chmod(self._frames_dir, _PRIVATE_DIR)

    def _scan_bytes(self) -> int:
        """Bytes already on disk (JSONL + frames), so the limit holds across restarts.

        Runs with no lock held. On an OSError it returns what it counted so far.
        """
        total = 0
        try:
            if self._jsonl.exists():
                total += self._jsonl.stat().st_size
            if self._frames_dir.is_dir():
                with os.scandir(self._frames_dir) as it:
                    for entry in it:
                        if entry.is_file():
                            total += entry.stat().st_size
        except OSError as exc:
            self._log_rate("scan", "human-drive recording: could not measure existing files: %s",
                           _short(exc))
        return total

    def _log_rate(self, key: str, msg: str, *args: Any) -> None:
        """Log at most once per ``_LOG_INTERVAL_S`` per key (warning level).

        Takes ``self._lock``: callers must not hold it.
        """
        now = self._clock()
        with self._lock:
            last = self._last_log.get(key)
            if last is not None and now - last < _LOG_INTERVAL_S:
                return
            self._last_log[key] = now
        logger.warning(msg, *args)

    # -- observability ----------------------------------------------------
    def status(self) -> dict:
        """Counters for ``Brain.state()``. Never raises."""
        with self._lock:
            return {
                "enabled": self._enabled,
                "recording": self._recording,
                "full": self._full,
                "low_space": self._low_space,
                "backoff": self._backoff_until is not None and self._clock() < self._backoff_until,
                "samples": self._samples,
                "skipped_idle": self._skipped_idle,
                "skipped_no_frame": self._skipped_no_frame,
                "skipped_link_down": self._skipped_link_down,
                "skipped_settling": self._skipped_settling,
                "skipped_low_space": self._skipped_low_space,
                "skipped_backoff": self._skipped_backoff,
                "write_errors": self._write_errors,
                "bytes": self._bytes,
                "limit_bytes": self._max_bytes,
                "min_free_bytes": self._min_free_bytes,
            }


def _write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` with mode 0600 (created or truncated). Raises OSError."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _PRIVATE_FILE)
    try:
        os.fchmod(fd, _PRIVATE_FILE)
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError(f"short write to {path.name}")
            view = view[n:]
    finally:
        os.close(fd)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _short(exc: BaseException, limit: int = 160) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= limit else text[:limit] + "..."
