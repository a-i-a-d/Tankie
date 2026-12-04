"""Editable settings for the Pi UI config tab (issue #199, part 1).

The config tab edits three files:

    brain    /etc/tankie/brain.yaml          (read by tankie-brain at start)
    bridge   /etc/tankie/serial_bridge.yaml  (read by tankie-serial at start)
    ui       /etc/tankie/ui.yaml             (on_driver_disconnect live; login live)

Brain and bridge changes need a restart of their service. Modes and
maintenance are live on the control tab and are not edited here.

Validation is a small schema in this module, not an import of the brain
package: the UI venv holds only the UI requirements (no brain dependencies).
``tests/brain/test_ui_config_drift.py`` runs in the brain venv and checks that
the defaults, enum choices and keys here still match ``brain/config.py`` and
the bridge's ``DEFAULTS``.

Stdlib + PyYAML only (via ``ui.config``). Nothing here reads a secret.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from .config import (
    FILE_WRITE_LOCK,
    ON_DRIVER_DISCONNECT_CHOICES,
    ConfigError,
    atomic_write_yaml,
    read_mapping,
)

__all__ = [
    "BRAIN_CONFIG_PATH",
    "BRIDGE_CONFIG_PATH",
    "GROUPS",
    "SettingsError",
    "Field",
    "SettingsPaths",
    "restart_message",
    "validate_values",
    "read_group",
    "write_group",
]

log = logging.getLogger("ui.settings")

BRAIN_CONFIG_PATH = "/etc/tankie/brain.yaml"
BRIDGE_CONFIG_PATH = "/etc/tankie/serial_bridge.yaml"
BRAIN_SERVICE = "tankie-brain"
BRIDGE_SERVICE = "tankie-serial"

# Bridge modes (bridge.py CONTROL_MODES). Brain modes come from brain/config.py.
_MODES = ("ai", "human")
_HUMAN_MODE_TASK = ("cancel", "pause")  # brain/config.py HUMAN_MODE_TASK_CHOICES
# Used with fullmatch(): no ^ or $, because $ also matches before a trailing newline.
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*")
_MAX_NAME_LEN = 128


class SettingsError(ValueError):
    """Invalid values. ``errors`` maps each setting name to a message."""

    def __init__(self, errors: Dict[str, str]) -> None:
        super().__init__("invalid settings: " + ", ".join(sorted(errors)))
        self.errors = errors


@dataclass(frozen=True)
class Field:
    """One editable setting. ``name`` is the dotted path in the YAML file."""

    kind: str                      # "str" | "int" | "float" | "bool" | "enum"
    default: Any
    lo: Any = None                 # int/float bounds, inclusive
    hi: Any = None
    choices: Tuple[str, ...] = ()  # enum values
    pattern: Optional[re.Pattern] = None

    def check(self, value: Any) -> Tuple[Any, Optional[str]]:
        """Return ``(clean_value, None)`` or ``(None, message)``. Types are strict:
        a JSON string is never accepted for a number, and a bool never for an int."""
        if self.kind == "bool":
            if isinstance(value, bool):
                return value, None
            return None, "must be true or false"
        if self.kind == "enum":
            if isinstance(value, str) and value in self.choices:
                return value, None
            return None, "must be one of: " + ", ".join(self.choices)
        if self.kind == "str":
            if (isinstance(value, str) and 1 <= len(value) <= _MAX_NAME_LEN
                    and (self.pattern is None or self.pattern.fullmatch(value))):
                return value, None
            return None, (f"must be 1-{_MAX_NAME_LEN} characters: letters, digits "
                          "and . _ : / + -")
        if self.kind == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                return None, f"must be a whole number from {self.lo} to {self.hi}"
            if not self.lo <= value <= self.hi:
                return None, f"must be a whole number from {self.lo} to {self.hi}"
            return value, None
        if self.kind == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value):
                return None, f"must be a number from {self.lo} to {self.hi}"
            if not self.lo <= value <= self.hi:
                return None, f"must be a number from {self.lo} to {self.hi}"
            return float(value), None
        raise AssertionError(f"unknown field kind {self.kind!r}")  # schema bug


# --- the schema --------------------------------------------------------------
# Defaults equal the built-in defaults of the real config loaders. The drift
# test (tests/brain) enforces that. Ranges are this UI's own sanity limits.

BRAIN_FIELDS: Mapping[str, Field] = {
    "vlm_model": Field("str", "ornith-1.5-9b-obliterated-q4", pattern=_MODEL_NAME),
    "detection_model": Field("str", "rfdetr-base", pattern=_MODEL_NAME),
    "stt_model": Field("str", "whisper-1", pattern=_MODEL_NAME),
    "tts_model": Field("str", "qwen3-tts-0.6b-custom-voice", pattern=_MODEL_NAME),
    "reflex_hz": Field("int", 10, 1, 50),
    # Pending drive TTL (#140): brain/config.py accepts (0, 30]; 0 would expire
    # every drive before it runs, so the lower bound is just above zero.
    "pending_drive_ttl_s": Field("float", 2.0, 0.1, 30.0),
    # Max decision age (#140, fix 1): brain/config.py accepts (0, 120].
    "deliberate_max_decision_age_s": Field("float", 15.0, 0.1, 120.0),
    "deliberate_hz": Field("int", 1, 1, 5),
    "timeouts.chat_s": Field("float", 5.0, 0.5, 60.0),
    "timeouts.vlm_chat_s": Field("float", 60.0, 5.0, 600.0),
    "human_mode_task": Field("enum", "cancel", choices=_HUMAN_MODE_TASK),
    # Human-drive recording (#196, decision A10: off by default). The ranges are
    # the ones brain/config.py accepts: record_human_hz in (0, 10], the others
    # whole numbers (max_mb >= 1, min_free_mb >= 0).
    "record_human_drive": Field("bool", False),
    "record_human_hz": Field("float", 2.0, 0.01, 10.0),
    "record_human_max_mb": Field("int", 500, 1, 1000000),
    "record_human_min_free_mb": Field("int", 200, 0, 1000000),
}

BRIDGE_FIELDS: Mapping[str, Field] = {
    "auto_profile.enabled": Field("bool", True),
    "auto_profile.max_speed": Field("int", 40, 1, 255),
    "auto_profile.max_steer": Field("int", 255, 1, 255),
    "human_profile.enabled": Field("bool", False),
    "human_profile.max_speed": Field("int", 255, 1, 255),
    "human_profile.max_steer": Field("int", 255, 1, 255),
    "control_start.drive": Field("enum", "human", choices=_MODES),
    "control_start.camera": Field("enum", "human", choices=_MODES),
    "maintenance_start": Field("bool", False),
    # Floor 400 ms: the browser resends every 100 ms and the hub keep-alive
    # fires at 200-300 ms, so a shorter timeout cuts out on Wi-Fi jitter.
    "command_timeout_ms_human": Field("int", 500, 400, 2000),
}

# The UI group has no file section of its own: on_driver_disconnect is written
# to ui.yaml, and the login (username, password) goes through ``write_auth``.
UI_FIELDS: Mapping[str, Field] = {
    "on_driver_disconnect": Field("enum", "stay_human", choices=ON_DRIVER_DISCONNECT_CHOICES),
}

GROUPS = ("brain", "bridge", "ui")  # display order
_FIELDS_BY_GROUP = {"brain": BRAIN_FIELDS, "bridge": BRIDGE_FIELDS, "ui": UI_FIELDS}
# Groups whose service reads the file only at start. The UI group is live.
_RESTART_SERVICE = {"brain": BRAIN_SERVICE, "bridge": BRIDGE_SERVICE}
# Mode for a file the UI creates (the installers create these files, so this
# is a fallback). Each file is owned by the UI user. Brain and bridge files
# only need owner write; the UI file holds a password hash, so 0600.
_NEW_MODE = {"brain": 0o644, "bridge": 0o644, "ui": 0o600}


@dataclass(frozen=True)
class SettingsPaths:
    brain: str = BRAIN_CONFIG_PATH
    bridge: str = BRIDGE_CONFIG_PATH
    ui: str = "/etc/tankie/ui.yaml"


def fields_for(group: str) -> Mapping[str, Field]:
    return _FIELDS_BY_GROUP[group]


def restart_message(group: str) -> Optional[str]:
    """What the UI shows after a save: the restart needed, or None if live."""
    service = _RESTART_SERVICE.get(group)
    if service is None:
        return None
    return f"saved; restart {service} to apply (sudo systemctl restart {service})"


def validate_values(group: str, values: Mapping[str, Any]) -> Dict[str, Any]:
    """Check ``values`` (dotted name -> value) against the group's schema.

    Unknown names are errors too. Returns the clean values. Raises
    :class:`SettingsError` with every bad name, so the form can show them all.
    """
    fields = fields_for(group)
    clean: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for name, value in values.items():
        spec = fields.get(name)
        if spec is None:
            errors[str(name)] = "unknown setting"
            continue
        ok, message = spec.check(value)
        if message is None:
            clean[name] = ok
        else:
            errors[name] = message
    if errors:
        raise SettingsError(errors)
    return clean


def _get_path(data: Mapping[str, Any], dotted: str, default: Any) -> Any:
    node: Any = data
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return default
        node = node[part]
    return node


def _set_path(data: Dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = data
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def read_group(path: Path, group: str) -> Dict[str, Any]:
    """Current values of ``group`` from its file. A missing file gives the defaults.

    Raises :class:`ConfigError` for bad YAML. Values are coerced to the
    schema's type, so a hand-edited ``reflex_hz: "5"`` shows as its default
    (the file itself is left alone until the next save).
    """
    data = read_mapping(path)
    out: Dict[str, Any] = {}
    for name, spec in fields_for(group).items():
        raw = _get_path(data, name, spec.default)
        clean, message = spec.check(raw)
        out[name] = clean if message is None else spec.default
    return out


def write_group(path: Path, group: str, values: Mapping[str, Any]) -> None:
    """Validate ``values`` and merge them into the group's file.

    Only the named keys change; every other key in the file is kept. The
    write is atomic (see ``config.atomic_write_yaml``). Raises
    :class:`SettingsError` before touching the file, or :class:`ConfigError`
    if the existing file is not usable YAML. ``OSError`` propagates.
    """
    clean = validate_values(group, values)
    # Read-modify-write under one lock: two saves at once must not lose keys.
    with FILE_WRITE_LOCK:
        data = read_mapping(path)
        for name, value in clean.items():
            _set_path(data, name, value)
        atomic_write_yaml(path, data, new_mode=_NEW_MODE[group])
    log.info("settings: %s saved (%s)", group, ", ".join(sorted(clean)))
