"""Non-blocking "latest frame" grabber for the Tankie brain (issue #74, Phase 1 T3).

The reflex loop (Phase 2) needs the *newest* camera frame on every cycle and
must **never block** waiting for one. This module provides:

* ``FrameSource``  -- the protocol a frame producer implements (``read()``).
* ``LLHLSSource``  -- primary: a persistent ``cv2.VideoCapture`` on the LL-HLS
  stream (D5), driven by a daemon decode thread that always keeps the newest
  decoded frame.
* ``HTTPHLSSource``-- fallback (Q2, option (a)): a pure-HTTP LL-HLS poller
  (``httpx`` playlist walk -> latest ``.ts`` segment -> decode). A different
  *transport* (plain HTTP vs FFmpeg HLS demux), not a "no-cv2" escape hatch --
  it still needs ``cv2`` to decode. Segments are real video (H.264/MPEG-4 in
  an MPEG-TS container), so they are decoded with ``cv2.VideoCapture`` on a
  ``file://`` URL (``cv2.imdecode`` only handles still images); the
  ``imdecode`` path is kept as a fallback for still-image streams.
* ``rtsp://`` URLs are always routed to ``LLHLSSource`` (issue #107):
  OpenCV's FFmpeg backend handles RTSP natively, while ``HTTPHLSSource`` is
  HTTP-only (``httpx`` raises ``UnsupportedProtocol`` on ``rtsp://``).
* ``FrameGrab``    -- the consumer-facing wrapper: a daemon thread that reads
  the source every ``interval_s`` and keeps ``(frame, monotonic())``;
  ``read_latest()`` returns the stored frame **only if** it is younger than
  ``stale_after_s`` **and the stream is not frozen** (issue #109: a source
  that keeps delivering the *same* frame is reported stale after a bounded
  time, via a per-frame content fingerprint), else ``None`` (the reflex loop
  treats ``None`` as "no perception this cycle").

Design rules (from the #74 plan):
  * ``cv2`` and ``httpx`` are imported **lazily inside the worker thread** so
    that importing this module (and the reflex loop) works even when ``cv2``
    is not installed; any ``ImportError`` / decode failure / network failure
    surfaces as ``None`` from ``read()`` -- never an exception to the caller.
  * Both sources keep the **last good frame** so a single dropped segment or
    a momentary network blip does not blank the loop; the staleness guard in
    ``FrameGrab.read_latest()`` is what eventually reports "dead".
  * ``LLHLSSource`` holds a **persistent** reader (mediamtx is
    ``sourceOnDemand`` -- re-opening per call would re-buffer LL-HLS and fight
    the 10 s camera timeout).
  * ``start()`` / ``stop()`` are idempotent; ``read_latest()`` worst-case cost
    is a lock + a timestamp compare (no I/O, no decode).

No LocalAI calls, no bridge traffic (out of scope for T3).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Optional, Protocol, runtime_checkable

log = logging.getLogger("tankie-brain.frame_grab")

# ---------------------------------------------------------------------------
# FrameSource protocol
# ---------------------------------------------------------------------------
@runtime_checkable
class FrameSource(Protocol):
    """A frame producer. ``read()`` returns the newest frame or ``None``."""

    def read(self) -> "Optional[object]":  # np.ndarray | None
        ...


# ---------------------------------------------------------------------------
# LL-HLS via OpenCV (primary, D5)
# ---------------------------------------------------------------------------
class LLHLSSource:
    """Persistent ``cv2.VideoCapture`` on an LL-HLS (or RTSP) URL.

    A daemon decode thread continuously calls ``cap.read()`` and keeps the
    newest frame. ``read()`` returns that frame (or ``None`` before the first
    good frame / after a failure) without blocking the caller.

    ``cv2`` is imported lazily inside the decode thread; if it is missing the
    thread exits immediately and ``read()`` keeps returning ``None``.

    Issue #161: if ``cap.read()`` fails ``MAX_REOPEN_FAILS`` times in a row
    (a dead stream, not a momentary blip) the capture is released and
    re-opened, so a mediamtx restart or network blip recovers on its own.
    """

    MAX_REOPEN_FAILS = 20
    REOPEN_BACKOFF_S = 0.5

    def __init__(self, url: str, timeout_s: float = 2.0) -> None:
        self._url = url
        self._timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._frame = None
        self._ts: Optional[float] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        """Start the decode thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._decode_loop, name="llhls-decode", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop the decode thread and release the capture (idempotent)."""
        self._stop.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None:
            t.join(timeout=2.0)

    def close(self) -> None:
        """Alias for :meth:`stop` (context-manager friendly)."""
        self.stop()

    # -- FrameSource ------------------------------------------------------
    def read(self):
        """Return the newest decoded frame, or ``None`` (never blocks > lock)."""
        self.start()
        with self._lock:
            return self._frame

    def age_s(self) -> Optional[float]:
        """Seconds since the last good frame, or ``None`` if none yet."""
        with self._lock:
            if self._ts is None:
                return None
            return max(0.0, time.monotonic() - self._ts)

    # -- internals --------------------------------------------------------
    def _decode_loop(self) -> None:
        try:
            import cv2  # lazy: module import must work without cv2
        except Exception:
            return  # cv2 unavailable -> read() keeps returning None
        cap = None
        fail_count = 0
        try:
            try:
                cap = cv2.VideoCapture(self._url)
            except Exception as e:
                log.warning("LL-HLS capture open failed: %s", e)
                cap = None
            while not self._stop.is_set():
                if cap is None:
                    # (re)open after repeated failures; brief backoff first
                    if self._stop.wait(self.REOPEN_BACKOFF_S):
                        break
                    try:
                        cap = cv2.VideoCapture(self._url)
                    except Exception as e:
                        # A failed re-open must not kill the decode thread
                        # (issue #161 review): log it and retry on the next
                        # iteration instead of wedging permanently.
                        log.warning("LL-HLS capture re-open failed: %s", e)
                        cap = None
                        fail_count = 0
                        continue
                    fail_count = 0
                    continue
                try:
                    ok, frame = cap.read()
                except Exception as e:
                    # A raising read (cv2.error on some backends) is a failed
                    # read, not a fatal one: count it so the MAX_REOPEN_FAILS
                    # path recovers instead of the outer except killing the
                    # decode thread (issue #161 review).
                    log.warning("LL-HLS read raised: %s", e)
                    ok, frame = False, None
                if ok and frame is not None:
                    fail_count = 0
                    with self._lock:
                        self._frame = frame
                        self._ts = time.monotonic()
                else:
                    fail_count += 1
                    if fail_count >= self.MAX_REOPEN_FAILS:
                        # the capture is dead (mediamtx restart, network blip):
                        # release it and re-open on the next iteration (#161)
                        log.warning(
                            "LL-HLS decode failed %d times; reopening capture %s",
                            self.MAX_REOPEN_FAILS, self._url)
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                        fail_count = 0
                    else:
                        # momentary failure: keep last good frame; small backoff
                        self._stop.wait(0.05)
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# LL-HLS via plain HTTP (fallback, Q2 option (a))
# ---------------------------------------------------------------------------
def _hls_first_variant_uri(master_text: str) -> Optional[str]:
    """Return the URI of the first variant in an HLS master playlist.

    The tag is ``#EXT-X-STREAM-INF:<attrs>`` (its quoted attributes may hold
    ``#`` or ``,``, so the attribute list is not parsed); the variant URI is
    the next line that is neither blank nor a ``#`` comment/tag line (e.g.
    ``#EXT-X-MEDIA`` or ``#EXT-X-INDEPENDENT-SEGMENTS`` in between are
    skipped). Handles ``\\n`` and ``\\r\\n`` line endings. ``None`` if the
    text has no variant (i.e. it is already a media playlist).
    """
    lines = master_text.splitlines()
    for i, raw in enumerate(lines):
        if not raw.strip().startswith("#EXT-X-STREAM-INF"):
            continue
        for nxt in lines[i + 1:]:
            uri = nxt.strip()
            if uri and not uri.startswith("#"):
                return uri
        return None
    return None


class HTTPHLSSource:
    """Pure-HTTP LL-HLS poller (``httpx`` + ``cv2``).

    A daemon poller thread fetches the master playlist (first variant), then
    the media playlist, takes the **last** ``EXTINF`` segment, downloads it,
    and decodes it: real video segments (H.264/MPEG-4 in an MPEG-TS
    container) go through ``cv2.VideoCapture("file://…")`` (``cv2.imdecode``
    only decodes *still images* and returns ``None`` for transport streams --
    issue #107); the ``imdecode`` path is kept for still-image streams.
    Only a *new* segment (different URL than the last decoded) is fetched,
    so the poller is cheap.

    ``httpx`` and ``cv2`` are imported lazily; any failure (missing module,
    network error, bad playlist, undecodable segment) -> ``read()`` returns
    ``None``. The last good frame is kept until the poller produces a newer
    one (the ``FrameGrab`` staleness guard is what reports "dead").
    """

    def __init__(
        self,
        url: str,
        poll_s: float = 0.5,
        timeout_s: float = 2.0,
        *,
        client=None,
    ) -> None:
        self._url = url
        self._poll_s = float(poll_s)
        self._timeout_s = float(timeout_s)
        self._client = client  # injectable httpx.Client (tests)
        self._lock = threading.Lock()
        self._frame = None
        self._ts: Optional[float] = None
        self._last_segment: Optional[str] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._poller, name="http-hls-poll", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None:
            t.join(timeout=2.0)

    def close(self) -> None:
        self.stop()

    # -- FrameSource ------------------------------------------------------
    def read(self):
        self.start()
        with self._lock:
            return self._frame

    def age_s(self) -> Optional[float]:
        with self._lock:
            if self._ts is None:
                return None
            return max(0.0, time.monotonic() - self._ts)

    # -- internals --------------------------------------------------------
    def _client_or_none(self):
        if self._client is not None:
            return self._client
        try:
            import httpx  # lazy
        except Exception:
            return None
        return httpx.Client(timeout=self._timeout_s)

    def _poller(self) -> None:
        client = self._client_or_none()
        if client is None:
            return
        try:
            while not self._stop.is_set():
                try:
                    seg = self._latest_segment(client)
                    if seg is not None and seg != self._last_segment:
                        frame = self._decode(client, seg)
                        if frame is not None:
                            with self._lock:
                                self._frame = frame
                                self._ts = time.monotonic()
                            self._last_segment = seg
                except Exception:
                    pass  # network / playlist error: keep last good frame
                self._stop.wait(self._poll_s)
        finally:
            if self._client is None:
                try:
                    client.close()
                except Exception:
                    pass

    def _latest_segment(self, client) -> Optional[str]:
        """Resolve the master -> media playlist -> last segment URL."""
        from urllib.parse import urljoin

        master = client.get(self._url, timeout=self._timeout_s)
        if master.status_code >= 400:
            return None
        master_text = master.text
        variant = _hls_first_variant_uri(master_text)
        if variant is not None:
            base = urljoin(self._url, variant)
        else:
            base = self._url  # already a media playlist

        media = client.get(base, timeout=self._timeout_s)
        if media.status_code >= 400:
            return None
        segments = [
            line.strip()
            for line in media.text.splitlines()
            if line.strip() and not line.startswith("#")
        ]
        if not segments:
            return None
        return urljoin(base, segments[-1])

    def _decode(self, client, segment_url: str):
        """Fetch the segment and decode it to a BGR ``np.ndarray`` (or None).

        Real LL-HLS segments are *video* (H.264/MPEG-4 in an MPEG-TS
        container): ``cv2.imdecode`` only decodes still images (JPEG/PNG) and
        returns ``None`` for them (issue #107). So the primary path writes the
        bytes to a temp file and runs ``cv2.VideoCapture("file://…")`` -- the
        same FFmpeg demux/decode stack as :class:`LLHLSSource`. The
        ``cv2.imdecode`` path is kept as a fallback for streams that serve
        still images as "segments".
        """
        resp = client.get(segment_url, timeout=self._timeout_s)
        if resp.status_code >= 400:
            return None
        data = resp.content
        if not data:
            return None
        try:
            import cv2  # lazy
        except Exception:
            return None
        arr = self._decode_video_bytes(cv2, data)
        if arr is not None:
            return arr
        return self._decode_image_bytes(cv2, data)

    @staticmethod
    def _decode_video_bytes(cv2, data: bytes):
        """Decode a video segment (``.ts``/``.m4s``) to its last frame.

        ``cv2.VideoCapture`` on a ``file://`` URL runs the FFmpeg demuxer +
        decoder on the container -- this is what actually works for H.264 /
        MPEG-4 transport streams (``cv2.imdecode`` cannot).
        """
        import os
        import tempfile

        fd, path = tempfile.mkstemp(suffix=".ts", prefix="tankie-hls-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            cap = cv2.VideoCapture("file://" + path)
            try:
                if not cap.isOpened():
                    return None
                frame = None
                while True:
                    ok, f = cap.read()
                    if not ok or f is None:
                        break
                    frame = f
                return frame
            finally:
                cap.release()
        except Exception:
            return None
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    @staticmethod
    def _decode_image_bytes(cv2, data: bytes):
        """Decode a still-image segment (JPEG/PNG) -- the legacy path."""
        import numpy as np  # lazy

        try:
            buf = np.frombuffer(data, dtype=np.uint8)
            return cv2.imdecode(buf, cv2.IMREAD_COLOR)
        except Exception:
            try:
                return cv2.imdecode(data, cv2.IMREAD_COLOR)  # older cv2 accepts bytes
            except Exception:
                return None


# ---------------------------------------------------------------------------
# FrameGrab -- the consumer-facing wrapper
# ---------------------------------------------------------------------------
class FrameGrab:
    """Read ``source`` on a daemon thread; serve the latest *fresh* frame.

    ``read_latest()`` returns the stored frame only if it is younger than
    ``stale_after_s`` (monotonic) **and the content is not frozen** (issue
    #109), else ``None``. Two independent freshness guards:

    * **delivery liveness** -- a source that returns ``None`` keeps the last
      good frame until it goes stale (a single dropped segment does not blank
      the reflex loop);
    * **content liveness** -- a source that keeps delivering the *same* frame
      (a stuck camera/encoder repeating its last frame) is reported stale
      after ``stale_after_s`` of no *new* frame: each read is fingerprinted
      (see :func:`_fingerprint`: the shape plus a copy of a subsampled view,
      not the whole frame) and only a frame whose fingerprint differs from the
      last *distinct* one resets the frozen clock and grows the ring.

    ``frozen_s()`` reports the seconds since the last *distinct* frame (the
    VLM prompt / ``Brain.state()`` surface this so a stale view is visible);
    ``age_s()`` keeps its meaning (seconds since the last delivery).

    ``start()`` / ``stop()`` are idempotent. ``read_latest()`` worst-case cost
    is a lock + a timestamp compare (no I/O, no decode).
    """

    def __init__(
        self,
        source: FrameSource,
        interval_s: float = 0.2,
        stale_after_s: float = 3.0,
        ring_size: int = 4,
    ) -> None:
        self._source = source
        self._interval_s = max(0.01, float(interval_s))
        self._stale_after_s = max(0.0, float(stale_after_s))
        self._ring_size = max(1, int(ring_size))
        self._lock = threading.Lock()
        self._frame = None
        # issue #109: two freshness clocks --
        #   _ts_last_delivery: last non-None read() (the stream is alive);
        #   _ts_last_distinct: last frame whose *content* changed (not frozen).
        self._ts_last_delivery: Optional[float] = None
        self._ts_last_distinct: Optional[float] = None
        # (shape, bytes) of the subsampled view for numpy frames; bytes for
        # encoded blobs. See _fingerprint().
        self._last_fp: Optional[Any] = None
        self._ring: deque = deque(maxlen=self._ring_size)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="frame-grab", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None:
            t.join(timeout=2.0)

    # -- consumer API -----------------------------------------------------
    def read_latest(self):
        """Newest frame if fresh, else ``None``.

        Fresh means **both** (issue #109):

        * the stream is delivering frames (last non-None read within
          ``stale_after_s``), and
        * the stream is not frozen (last *distinct* frame within
          ``stale_after_s``).

        A source that repeats the same frame is therefore reported stale
        after a bounded time -- the reflex loop stops instead of driving on a
        stale view.
        """
        with self._lock:
            if self._frame is None or self._ts_last_delivery is None:
                return None
            if self._stale(self._ts_last_delivery):
                return None
            if self._stale(self._ts_last_distinct):
                return None
            return self._frame

    def age_s(self) -> Optional[float]:
        """Seconds since the last *delivery* (non-None read), or ``None``.

        Note (issue #109): a frozen stream still "delivers" -- use
        :meth:`frozen_s` for the age of the last *distinct* frame.
        """
        with self._lock:
            if self._ts_last_delivery is None:
                return None
            return max(0.0, time.monotonic() - self._ts_last_delivery)

    def frozen_s(self) -> Optional[float]:
        """Seconds since the last *distinct* frame, or ``None`` if none yet.

        issue #109: grows while a source keeps repeating the same frame;
        resets to ~0 when a new frame arrives. ``Brain.state()`` and the
        deliberation prompt surface this so a frozen view is visible.
        """
        with self._lock:
            if self._ts_last_distinct is None:
                return None
            return max(0.0, time.monotonic() - self._ts_last_distinct)

    def _stale(self, ts: Optional[float]) -> bool:
        """True when ``ts`` is missing or older than ``stale_after_s``."""
        if ts is None:
            return True
        return (time.monotonic() - ts) > self._stale_after_s

    def read_sequence(self, n: int = 4) -> list:
        """Return the last ``n`` distinct fresh frames, oldest first.

        Used by the deliberation loop (T5) to give the VLM a short sequence
        so it can infer motion. Frames are drawn from the ring buffer (up to
        ``ring_size`` most-recent frames). A frame is included only if it is
        younger than ``stale_after_s`` (same freshness rule as
        :meth:`read_latest`). If fewer than ``n`` fresh frames are available,
        the shorter list is returned. Returns ``[]`` when no fresh frame
        exists (the deliberation loop treats that as "no frames" and skips).

        Never raises.
        """
        n = max(1, int(n))
        with self._lock:
            # The ring only ever holds recent frames; the newest one's age is
            # the max age in the ring, so a single freshness check on it
            # covers the whole ring (same rule as read_latest()). issue #109:
            # a frozen stream (same frame repeated) is stale too -- the ring
            # would otherwise be full of copies of one frame.
            if self._ts_last_delivery is None:
                return []
            if self._stale(self._ts_last_delivery) or self._stale(
                self._ts_last_distinct
            ):
                return []
            # _ring holds the most-recent *distinct* frames in arrival order
            # (oldest -> newest). Take the last n.
            return list(self._ring)[-n:]

    # -- internals --------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self._source.read()
            except Exception:
                frame = None
            if frame is not None:
                now = time.monotonic()
                # issue #109: fingerprint the content. A repeated (frozen)
                # frame refreshes the delivery clock but NOT the distinct
                # clock -- and does not grow the ring with duplicates.
                fp = _fingerprint(frame)
                with self._lock:
                    self._frame = frame
                    self._ts_last_delivery = now
                    if fp is not None and fp != self._last_fp:
                        self._last_fp = fp
                        self._ts_last_distinct = now
                        self._ring.append(frame)
                    elif fp is None:
                        # Unfingerprintable frame: treat as distinct (safe --
                        # we can never prove it is a duplicate).
                        self._ts_last_distinct = now
                        self._ring.append(frame)
            self._stop.wait(self._interval_s)


# ---------------------------------------------------------------------------
# frozen-frame fingerprint (issue #109, #164)
# ---------------------------------------------------------------------------
# Sampling stride for the numpy fingerprint. Every 16th pixel in each axis:
# cheap to copy at 5 Hz on a 512 MB Pi, yet any real change in the scene
# (motion, light, noise) moves many sampled pixels. Trade-off: a change that
# touches only un-sampled pixels is treated as a repeat (frozen).
_FP_STRIDE = 16


def _fingerprint(frame: Any) -> Optional[Any]:
    """A small, comparable fingerprint of ``frame``'s content, or ``None``.

    * numpy-style frame (2-D+): ``(shape, bytes)`` of the subsampled view
      ``frame[::16, ::16]``. The copy is only the sampled pixels, never the
      whole frame.
    * anything else (e.g. an already-encoded ``bytes`` blob): ``bytes(frame)``
      (a no-copy for ``bytes``).
    * ``None`` when the frame cannot be fingerprinted (the caller then treats
      it as distinct -- safe).
    """
    try:
        sub = frame[::_FP_STRIDE, ::_FP_STRIDE]
    except Exception:
        try:
            return bytes(frame)
        except Exception:
            return None
    try:
        return (tuple(sub.shape), sub.tobytes())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# factory
# ---------------------------------------------------------------------------
def build_frame_grab(config, *, prefer: str = "auto", client=None) -> "FrameGrab":
    """Build a :class:`FrameGrab` from a T1 ``BrainConfig`` (issue #74 / T3).

    Wires the configured ``cam_url`` to a :class:`FrameSource` (via
    :func:`create_source`) and applies ``grab_interval_s`` /
    ``grab_stale_after_s`` (and the HTTP poll/timeout for the fallback). This
    is the single place the reflex loop (Phase 2) constructs the grabber, so
    all knobs come from the config source (D10/D19) -- never literals.
    """
    source = create_source(
        config.cam_url,
        prefer=prefer,
        poll_s=getattr(config, "grab_http_poll_s", 0.5),
        timeout_s=getattr(config, "grab_http_timeout_s", 2.0),
        client=client,
    )
    return FrameGrab(
        source,
        interval_s=getattr(config, "grab_interval_s", 0.2),
        stale_after_s=getattr(config, "grab_stale_after_s", 3.0),
        ring_size=getattr(config, "deliberate_frames", 4),
    )


def create_source(
    url: str,
    *,
    prefer: str = "auto",
    poll_s: float = 0.5,
    timeout_s: float = 2.0,
    client=None,
) -> FrameSource:
    """Pick a :class:`FrameSource` for ``url``.

    ``prefer`` is ``"auto"`` (the default: ``LLHLSSource`` for both
    ``http(s)://…m3u8`` and ``rtsp://`` URLs), ``"cv2"`` (force
    ``LLHLSSource``), or ``"http"`` (force ``HTTPHLSSource`` -- HTTP-only,
    so an ``rtsp://`` URL is redirected to ``LLHLSSource`` with a warning;
    issue #107). The choice is a config decision (D5 / Q2), not a code branch
    in the reflex loop.
    """
    scheme = url.split("://", 1)[0].lower() if "://" in url else ""
    if scheme == "rtsp":
        # RTSP is a binary protocol -- httpx (and thus HTTPHLSSource) raises
        # UnsupportedProtocol on it; OpenCV's FFmpeg backend handles RTSP
        # natively, so rtsp:// always goes to LLHLSSource (issue #107).
        if prefer == "http":
            import logging

            logging.getLogger(__name__).warning(
                "frame_grab: prefer='http' is incompatible with an rtsp:// "
                "URL (httpx cannot speak RTSP); using LLHLSSource (cv2) "
                "instead of a source that would only ever return None."
            )
        return LLHLSSource(url, timeout_s=timeout_s)
    if prefer == "http":
        return HTTPHLSSource(url, poll_s=poll_s, timeout_s=timeout_s, client=client)
    if prefer == "cv2":
        return LLHLSSource(url, timeout_s=timeout_s)
    # auto: http(s) LL-HLS playlist -> LLHLSSource (cv2)
    return LLHLSSource(url, timeout_s=timeout_s)
