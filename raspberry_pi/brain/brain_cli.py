"""Operator CLI for the Tankie brain (issue #82, T6; A2: a new brain_cli.py).

A separate, ESP-agnostic CLI (keeps ``tankie-serial`` focused on the ESP
link) for the cross-process task channel (Q5/A5) and a read-only state view.
It talks to the brain **through the task file** (the established
cross-process pattern, like ``state.json``) — never directly to the motors
(invariant 3).

Commands:
    python3 brain_cli.py task "go find the red ball"   # set the task
    python3 brain_cli.py task clear                    # clear the task
    python3 brain_cli.py state [--pretty]              # print current state

``state`` prints a ``Brain.state()``-shaped JSON snapshot (default) or a
human table (``--pretty``). When the running brain's live state file
(``brain_state_file``, issue #210) is fresh (younger than about 2 s), that
snapshot is printed, with ``source: "live"``. Otherwise the CLI reads the
tank state file (via :func:`read_tank_state`, Q6) and the task file, and
prints them with ``source: "files"`` (and ``live_reason``, why the live file
was not used). In that fallback the live reflex / deliberation counters are
``null``: they exist only in the running brain process.

The control modes (issue #195) come from the bridge's state file
(``control`` / ``maintenance``). The file may be older than the bridge's live
state, so ``modes.source`` is ``"state_file"``. A missing file or no ``control``
block reads as paused.

No IP addresses or model names in this module (A4); the task/state file
paths come from the config source.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, List, Optional

from .brain import read_task_file, write_task_file
from .config import BrainConfig, load_config
from .control_modes import parse_control_state
from .deliberate import read_tank_state
from .live_state import read_live_state

__all__ = ["build_state", "build_state_with_source", "cmd_task", "cmd_state", "main"]


def _config() -> BrainConfig:
    return load_config()


def _read_modes(state_file: Optional[str], human_mode_task: str) -> dict:
    """The control modes from the bridge's state file (issue #195). Never raises."""
    reply: Any = None
    try:
        if state_file:
            with open(state_file) as f:
                reply = json.load(f)
    except (OSError, ValueError):
        reply = None
    snap = parse_control_state(reply)
    return {
        "source": "state_file",
        "readable": snap.readable,
        "drive": snap.drive,
        "camera": snap.camera,
        "maintenance": snap.maintenance,
        "pan": snap.pan,
        "tilt": snap.tilt,
        "paused": not snap.drive_ai,
        "paused_reason": snap.paused_reason,
        "human_mode_task": human_mode_task,
    }


def build_state(config: BrainConfig) -> dict:
    """Build a ``Brain.state()``-shaped snapshot from the files + config.

    The CLI is a separate process, so it can only see what is on disk:
    the tank state file (Q6) and the task file (Q5). The live reflex /
    deliberation counters are in-memory in the running brain process and are
    reported as ``None`` here (populated by ``Brain.state()`` in-process).
    Never raises.
    """
    tank: Optional[dict] = None
    try:
        state = read_tank_state(config.state_file) if config.state_file else None
        if state is not None:
            tank = state.model_dump(mode="json")
    except Exception:  # noqa: BLE001
        tank = None

    task: Optional[str] = None
    try:
        task = read_task_file(config.task_file) if config.task_file else None
    except Exception:  # noqa: BLE001
        task = None

    return {
        "source": "files",
        "tank": tank,
        "task": task,
        "last_reflex": None,
        "last_deliberation": None,
        "modes": _read_modes(config.state_file, config.human_mode_task),
        "liveness": {
            "reflex_ticks": None,
            "reflex_stops_sent": None,
            "deliberation_calls": None,
            "deliberation_errors": None,
            "deliberation_valid_actions": None,
        },
        "config": {
            "vlm_model": config.vlm_model,
            "detection_model": config.detection_model,
            "reflex_hz": config.reflex_hz,
            "deliberate_hz": config.deliberate_hz,
            "deliberate_frames": config.deliberate_frames,
            "bridge_socket": config.bridge_socket,
            "state_file": config.state_file,
            "task_file": config.task_file,
            "human_mode_task": config.human_mode_task,
        },
    }


def build_state_with_source(config: BrainConfig) -> dict:
    """The live snapshot when the brain's live file is fresh, else :func:`build_state`.

    ``source`` is ``"live"`` (with ``age_s``) or ``"files"`` (with
    ``live_reason``: missing, old, malformed...). Never raises.
    """
    live = read_live_state(config.brain_state_file) if config.brain_state_file \
        else {"stale": True, "reason": "no brain_state_file", "age_s": None, "state": None}
    if not live["stale"] and isinstance(live.get("state"), dict):
        state = dict(live["state"])
        state["source"] = "live"
        state["age_s"] = live["age_s"]
        return state
    state = build_state(config)
    state["live_reason"] = live["reason"]
    return state


def cmd_task(task: Optional[str], config: BrainConfig) -> int:
    """Set (or clear, when ``task`` is None) the task file (Q5/A5)."""
    ok = write_task_file(config.task_file, task)
    if not ok:
        print(f"error: could not write task file {config.task_file}", file=sys.stderr)
        return 1
    if task is None:
        print("task cleared")
    else:
        print(f"task set: {task}")
    return 0


def _render_pretty(state: dict) -> str:
    lines: List[str] = []
    if state.get("source") == "live":
        lines.append(f"Source: live (written {state.get('age_s')} s ago)")
    else:
        why = state.get("live_reason") or "not available"
        lines.append(f"Source: files (live state {why})")
    lines.append("")
    tank = state.get("tank") or {}
    lines.append("Tank state")
    for key in ("battery_v", "speed", "steer", "pan", "tilt", "net_mode", "net_ip"):
        if tank.get(key) is not None:
            lines.append(f"  {key}: {tank.get(key)}")
    if tank.get("link_up") is not None:
        lines.append(f"  link_up: {tank.get('link_up')}")
    if tank.get("last_rx_at") is not None:
        lines.append(f"  last_rx_at: {tank.get('last_rx_at')}")
    if tank.get("watchdog_fired") is not None:
        lines.append(f"  watchdog_fired: {tank.get('watchdog_fired')}")
    if not tank:
        lines.append("  (no tank state available)")
    lines.append("")
    lines.append(f"Task: {state.get('task') or '(none)'}")
    pending = state.get("pending_action")
    if pending:
        action = pending.get("action") or {}
        lines.append(f"Pending action: {action.get('cmd')} speed={action.get('speed')} "
                     f"steer={action.get('steer')} (age {pending.get('age_s')} s)")
    vlm = state.get("last_vlm")
    if vlm:
        lines.append(f"Last VLM decision: ok={vlm.get('ok')} latency={vlm.get('latency_s')} s "
                     f"reason={vlm.get('reason') or vlm.get('error') or ''}")
    modes = state.get("modes") or {}
    lines.append("")
    lines.append("Modes")
    if modes.get("readable"):
        lines.append(f"  drive: {modes.get('drive')}")
        lines.append(f"  camera: {modes.get('camera')}")
        lines.append(f"  maintenance: {modes.get('maintenance')}")
    else:
        lines.append("  drive: unknown (no control state)")
    if modes.get("paused"):
        lines.append(f"  paused: yes ({modes.get('paused_reason')})")
    else:
        lines.append("  paused: no")
    if modes.get("pan") is not None or modes.get("tilt") is not None:
        lines.append(f"  pan/tilt: {modes.get('pan')}/{modes.get('tilt')}")
    lines.append(f"  human_mode_task: {modes.get('human_mode_task')}")
    lines.append(f"  source: {modes.get('source')}")
    cfg = state.get("config") or {}
    lines.append("")
    lines.append("Config")
    for key in ("vlm_model", "detection_model", "reflex_hz", "deliberate_hz",
                "deliberate_frames", "bridge_socket", "state_file", "task_file",
                "human_mode_task"):
        if key in cfg:
            lines.append(f"  {key}: {cfg.get(key)}")
    return "\n".join(lines)


def cmd_state(config: BrainConfig, *, pretty: bool = False) -> int:
    """Print the current state (JSON by default, ``--pretty`` for a table)."""
    state = build_state_with_source(config)
    if pretty:
        print(_render_pretty(state))
    else:
        print(json.dumps(state, indent=2, sort_keys=False))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="brain_cli",
        description="Operator CLI for the Tankie brain (task + state).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    task_p = sub.add_parser("task", help="set or clear the current task")
    task_p.add_argument(
        "value",
        nargs="*",
        help="the task text; use 'clear' (or no value) to clear the task",
    )

    state_p = sub.add_parser("state", help="print the current state")
    state_p.add_argument(
        "--pretty",
        action="store_true",
        help="print a human-readable table instead of JSON",
    )
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    config = _config()
    if args.command == "task":
        value = list(args.value)
        if not value or value == ["clear"]:
            return cmd_task(None, config)
        # Join multi-word tasks (the shell may split them).
        return cmd_task(" ".join(value), config)
    if args.command == "state":
        return cmd_state(config, pretty=args.pretty)
    return 2


if __name__ == "__main__":
    sys.exit(main())
