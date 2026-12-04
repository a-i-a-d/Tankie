"""Reads the brain's live state file for the control tab (issue #210).

The brain writes ``brain_state_file`` (see ``brain/live_state.py``, about twice
a second). This reader caches the file for ``BRAIN_CACHE_S`` (0.5 s, the same
lifetime as the bridge state cache), so any number of open tabs cost one file
read per interval.

A missing, old or unreadable file means "brain not running" (``stale``). A
malformed file also counts as stale, and is logged at most once per
``_LOG_INTERVAL_S``. The reader never raises.

The check itself is ``brain.live_state.read_live_state``. The brain package is
optional here: without it the UI shows "brain not running" and keeps working.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

try:  # the brain package is installed next to the UI, but may be absent
    from brain.live_state import FRESH_MAX_AGE_S, read_live_state
except ImportError:  # pragma: no cover - exercised by a subprocess test
    FRESH_MAX_AGE_S = 2.0
    read_live_state = None  # type: ignore[assignment]

__all__ = ["BrainStateReader", "BRAIN_CACHE_S", "unconfigured"]

log = logging.getLogger("ui.brain_state")

BRAIN_CACHE_S = 0.5
_LOG_INTERVAL_S = 30.0
_BAD_REASONS = ("malformed", "unsupported")


def _result(reason: str, state: Optional[Dict[str, Any]] = None, age_s: Optional[float] = None) -> Dict[str, Any]:
    return {"stale": True if state is None else False, "reason": reason,
            "age_s": age_s, "state": state}


def unconfigured() -> Dict[str, Any]:
    """The result when no state file is configured (the brain cannot be read)."""
    return _result("not configured")


class BrainStateReader:
    """Cached, thread-safe reader of the brain's live state file."""

    def __init__(
        self,
        path: str,
        *,
        cache_s: float = BRAIN_CACHE_S,
        max_age_s: float = FRESH_MAX_AGE_S,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._cache_s = max(0.0, float(cache_s))
        self._max_age_s = float(max_age_s)
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()  # guards the fields below
        self._cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._log_at: Optional[float] = None
        self.reads = 0  # file reads actually made (observability and tests)

    def read(self) -> Dict[str, Any]:
        """``{"stale", "reason", "age_s", "state"}``: the cached reading if fresh enough."""
        now = self._clock()
        with self._lock:
            if self._cache is not None and now - self._cache[0] < self._cache_s:
                return self._cache[1]
            self.reads += 1
        result = self._read_now()
        with self._lock:
            self._cache = (now, result)
        return result

    def _read_now(self) -> Dict[str, Any]:
        if read_live_state is None:
            return _result("brain package not installed")
        try:
            res = read_live_state(self._path, now=self._wall(), max_age_s=self._max_age_s)
        except Exception:  # noqa: BLE001 - the reader itself must not fail the push
            return _result("unreadable")
        reason = res.get("reason", "unreadable")
        if reason in _BAD_REASONS:
            self._log_malformed(reason)
        return {"stale": bool(res.get("stale", True)), "reason": reason,
                "age_s": res.get("age_s"), "state": res.get("state")}

    def _log_malformed(self, reason: str) -> None:
        now = self._clock()
        with self._lock:
            if self._log_at is not None and now - self._log_at < _LOG_INTERVAL_S:
                return
            self._log_at = now
        log.warning("brain state file %s is %s; showing the brain as not running",
                    self._path, reason)
