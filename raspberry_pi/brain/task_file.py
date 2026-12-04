"""The brain's task file: the cross-process task channel (issue #82, Q5/A5).

Stdlib only, so the Pi UI can import it from its own venv without the brain's
heavy dependencies (pydantic, httpx, numpy...). ``brain.brain`` re-exports
these names, so existing callers keep working.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

__all__ = ["read_task_file", "write_task_file"]

logger = logging.getLogger("brain.task_file")


def _parse_task_file(data: Any) -> Optional[str]:
    """Extract the task string from a parsed task-file payload (or None)."""
    if not isinstance(data, dict):
        return None
    task = data.get("task")
    if task is None or not isinstance(task, str):
        return None
    task = task.strip()
    return task or None


def read_task_file(path: Any) -> Optional[str]:
    """Read the current task from the task file (Q5/A5 cross-process channel).

    Returns the task string, or ``None`` when the file is missing, unreadable,
    bad JSON, non-dict, or carries a null/empty task. Never raises.
    """
    try:
        with open(path) as f:
            data = json.load(f)
        return _parse_task_file(data)
    except Exception:  # noqa: BLE001 - a bad task file must not crash the brain
        return None


def write_task_file(path: Any, task: Optional[str]) -> bool:
    """Atomically write the task file (``{"task": str|null, "updated_at": iso}``).

    ``task=None`` clears the task (writes ``{"task": null, ...}``). Uses a
    temp file + rename so a concurrent reader never sees a partial write.
    Returns ``True`` on success, ``False`` on any failure (never raises).
    """
    try:
        payload = {
            "task": (task.strip() if isinstance(task, str) and task.strip() else None),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        p = Path(path)
        parent = str(p.parent)
        if parent and parent not in (".",):
            p.parent.mkdir(parents=True, exist_ok=True)
        # A unique temp file in the same directory: two writers (two UI tabs, or
        # the UI and brain_cli) must not share one name. Same directory, so the
        # rename stays atomic on one filesystem.
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f, indent=2)
            os.chmod(tmp, 0o644)  # mkstemp creates 0600; keep the usual task-file mode
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("brain: could not write task file %r: %s", path, exc)
        return False
