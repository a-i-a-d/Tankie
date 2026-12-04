"""The brain's live state snapshot file (issue #210).

The brain writes ``Brain.state()`` as a small JSON file (default
``/run/tankie/brain_state.json``, tmpfs, so no SD-card wear). The Pi UI and
``brain_cli state`` read it. The file is replaced atomically (temp file in the
same directory, then ``os.replace``), so a reader sees the old or the new
snapshot, never a partial one.

Stdlib only, like :mod:`brain.task_file`: the UI venv imports this module
without the brain's dependencies (pydantic, httpx, numpy).

File shape: the snapshot's keys, plus ``version`` (``SCHEMA_VERSION``) and
``written_at`` (epoch seconds, set by the writer). A reader treats the file as
stale when ``written_at`` is older than ``FRESH_MAX_AGE_S``.

Secrets: keys whose name looks like a credential (``api_key``, ``token``,
``password``...) are dropped by :func:`redact` before anything is written.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Optional

__all__ = [
    "SCHEMA_VERSION",
    "FRESH_MAX_AGE_S",
    "redact",
    "to_jsonable",
    "write_live_state",
    "read_live_state",
]

SCHEMA_VERSION = 1
# A snapshot older than this (or from the future by more than this) is stale:
# the brain is not running. The writer runs at least every 0.5 s, so 2 s is
# four missed writes.
FRESH_MAX_AGE_S = 2.0
# The writer's file is a few KB. A bigger file is not ours: reject it unread.
MAX_FILE_BYTES = 256 * 1024
_MAX_STR_CHARS = 2000
_MAX_DEPTH = 12
# Key-name fragments that mark a credential. Matched case-insensitively.
_SECRET_KEY_HINTS = ("api_key", "apikey", "secret", "token", "password", "passwd",
                     "authorization", "credential")


def _is_secret_key(key: Any) -> bool:
    lowered = str(key).lower()
    return any(hint in lowered for hint in _SECRET_KEY_HINTS)


def to_jsonable(obj: Any, _depth: int = 0) -> Any:
    """A JSON-safe copy of ``obj``. Never raises.

    Datetimes become ISO strings, enums their value, pydantic models their
    JSON dump, sets and tuples lists. Non-finite floats become ``None`` (JSON
    has no NaN). Anything else unknown becomes its ``str()``, cut to a safe
    length. Strings are cut to ``_MAX_STR_CHARS``.
    """
    if _depth > _MAX_DEPTH:
        return None
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, str):
        return obj[:_MAX_STR_CHARS]
    if isinstance(obj, Enum):
        return to_jsonable(obj.value, _depth + 1)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)[:_MAX_STR_CHARS]
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v, _depth + 1)
                for k, v in obj.items() if not _is_secret_key(k)}
    if isinstance(obj, (set, frozenset)):
        return [to_jsonable(v, _depth + 1) for v in sorted(obj, key=repr)]
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v, _depth + 1) for v in obj]
    dump = getattr(obj, "model_dump", None)  # pydantic models
    if callable(dump):
        try:
            return to_jsonable(dump(mode="json"), _depth + 1)
        except Exception:  # noqa: BLE001 - fall through to str()
            pass
    try:
        return str(obj)[:_MAX_STR_CHARS]
    except Exception:  # noqa: BLE001
        return None


def redact(snapshot: Any) -> Any:
    """``snapshot`` as JSON-safe data with credential-like keys removed."""
    return to_jsonable(snapshot)


def write_live_state(path: Any, snapshot: dict, *, now: Optional[float] = None) -> None:
    """Atomically write ``snapshot`` (plus ``version`` and ``written_at``) to ``path``.

    The temp file lives in the same directory (so ``os.replace`` is a rename),
    with mode 0644 so the UI user can read it. Raises ``OSError`` on failure
    (the temp file is removed first). Serialisation cannot fail: the data is
    made JSON-safe first.
    """
    data = dict(redact(snapshot))
    data["version"] = SCHEMA_VERSION
    data["written_at"] = round(time.time() if now is None else float(now), 3)
    text = json.dumps(data, indent=2, allow_nan=False)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)  # mkstemp creates 0600; the UI reads this file
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _stale(reason: str) -> dict:
    return {"stale": True, "reason": reason, "age_s": None, "state": None}


def read_live_state(path: Any, *, now: Optional[float] = None,
                    max_age_s: float = FRESH_MAX_AGE_S) -> dict:
    """Read the live snapshot. Never raises.

    Returns ``{"stale", "reason", "age_s", "state"}``. ``reason`` is ``ok``
    (fresh; ``state`` is the snapshot dict), or why it is stale: ``missing``,
    ``unreadable``, ``malformed`` (bad JSON, not an object, no valid
    ``written_at``, too big), ``unsupported`` (other schema version), or
    ``old``.
    """
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return _stale("missing")
    except (OSError, TypeError, ValueError):
        return _stale("unreadable")
    if len(raw) > MAX_FILE_BYTES:
        return _stale("malformed")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _stale("malformed")
    if not isinstance(data, dict):
        return _stale("malformed")
    written = data.get("written_at")
    if isinstance(written, bool) or not isinstance(written, (int, float)) \
            or not math.isfinite(written):
        return _stale("malformed")
    if data.get("version") != SCHEMA_VERSION:
        return _stale("unsupported")
    age = (time.time() if now is None else float(now)) - float(written)
    if abs(age) > max_age_s:
        return {"stale": True, "reason": "old", "age_s": round(age, 3), "state": None}
    return {"stale": False, "reason": "ok", "age_s": round(age, 3), "state": data}
