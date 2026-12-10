"""Typed config loader for the Tankie brain (issue #72, Phase 1 T1).

Single config source (D10/D19), mirroring the #16 pattern re-landed in PR
#66. Precedence, highest wins:

    1. environment variable   (TANKIE_LOCALAI_BASE_URL / TANKIE_VLM_MODEL /
                               TANKIE_CAM_URL)
    2. brain.yaml             (raspberry_pi/conf/brain.yaml — the one file
                               an operator edits; on the Pi the systemd unit
                               points at /etc/tankie/brain.yaml through
                               TANKIE_BRAIN_CONFIG, issue #191)
    3. built-in defaults      (the values in this module)

The brain never crashes on config: a missing file, a corrupt file, or a
non-dict YAML all fall back to the built-in defaults (no exception).

No IP addresses are required in code (A4): the code default for the LocalAI
server is the dnsmasq hostname ``localai.local``. ``brain.yaml`` may carry
the static IP as a local override until dnsmasq is set up on the Pi
(#69 A4 follow-up).
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

import yaml

logger = logging.getLogger("brain.config")

# --------------------------------------------------------------------------
# env-var overrides (highest precedence). Only the three the #72 plan names.
# --------------------------------------------------------------------------
_ENV_OVERRIDES = {
    "TANKIE_LOCALAI_BASE_URL": "localai_base_url",
    "TANKIE_VLM_MODEL": "vlm_model",
    "TANKIE_CAM_URL": "cam_url",
    "TANKIE_GRAB_INTERVAL_S": "grab_interval_s",
    "TANKIE_GRAB_STALE_S": "grab_stale_after_s",
    "TANKIE_REFLEX_BLOCK_CLASSES": "reflex_block_classes",
    "TANKIE_REFLEX_OBSTACLE_ENABLED": "reflex_obstacle_enabled",
    "TANKIE_HUMAN_MODE_TASK": "human_mode_task",
    "TANKIE_RECORD_HUMAN_DRIVE": "record_human_drive",
    "TANKIE_RECORD_HUMAN_HZ": "record_human_hz",
    "TANKIE_RECORD_HUMAN_MAX_MB": "record_human_max_mb",
    "TANKIE_RECORD_HUMAN_MIN_FREE_MB": "record_human_min_free_mb",
    "TANKIE_BRAIN_STATE_FILE": "brain_state_file",
    "TANKIE_PENDING_DRIVE_TTL_S": "pending_drive_ttl_s",
    "TANKIE_DELIBERATE_MAX_DECISION_AGE_S": "deliberate_max_decision_age_s",
}

# Keys removed by issue #195 (superseded by the bridge control modes). They are
# ignored, and load_config logs a warning when one is still set.
_REMOVED_KEYS = {
    "reflex_idle_keepalive": "superseded by the bridge control modes (#195)",
}
_REMOVED_ENV = ("TANKIE_REFLEX_IDLE_KEEPALIVE",)

# What to do with the task when the drive mode switches ai -> human (#195).
HUMAN_MODE_TASK_CHOICES = ("cancel", "pause")

# Pending drive TTL (issue #140): a proposed drive older than this is expired by
# the reflex loop (the tank idles). Upper bound: a VLM decision is only a few
# seconds old when it is useful; 30 s is far beyond any sane drive hold.
PENDING_DRIVE_TTL_MAX_S = 30.0

# Max decision age (issue #140, fix 1): a VLM proposal whose latency plus the
# age of the frames it was based on exceeds this is dropped (the slot is
# cleared). Upper bound: the VLM call timeout (vlm_chat_s, 60 s by default).
DELIBERATE_MAX_DECISION_AGE_MAX_S = 120.0

# Human-drive recording (issue #196, decision A10: default off). Upper bound
# on record_human_hz: a sample is one JPEG, so a high rate fills the SD card.
RECORD_HUMAN_HZ_MAX = 10.0

# --------------------------------------------------------------------------
# Deliberation (System 2) default prompts (issue #81, T5; A2: configurable).
# Kept here (the single config source, D10/D19) so the deliberation loop
# brain.yaml / env so the phrasing changes without a code edit.
DEFAULT_SYSTEM_PROMPT = (
    "You are the deliberation layer of a tank robot.\n"
    "You receive camera frames, the current task, and the tank state.\n"
    "Decide the next action. Respond with a single JSON object:\n"
    '{"intent": "go_to|find|explore|stop|say|wait",\n'
    ' "cmd": "drive|pan|tilt|stop|none",\n'
    ' "speed": <int -100..100>, "steer": <int -255..255>,\n'
    ' "pan": <int 0..180 or null>, "tilt": <int 0..180 or null>,\n'
    ' "say": "<what to say, optional>", "reason": "<why>"}\n'
    "The reflex safety layer will clamp and may override. Focus on the task."
)
# ``{task}``, ``{state}`` and ``{frame_age}`` are the only placeholders;
# all three are always provided by brain.deliberate.build_vlm_prompt. A
# single user message because the T2 client attaches the image parts to the
# *last* user message. ``{frame_age}`` (issue #109) tells the VLM how old
# the newest frame is, so it does not reason about motion from a frozen view.
DEFAULT_USER_PROMPT_TEMPLATE = (
    "Current task: {task}\n"
    "Tank state: {state}\n"
    "Newest frame age: {frame_age}\n"
    "Decide the next action and respond with the JSON object."
)

# Scalar BrainConfig fields (the nested AutoProfile/Timeouts are handled
# separately). Kept in declaration order for a stable to_dict().
_SCALAR_FIELDS = (
    "localai_base_url",
    "localai_api_key",
    "vlm_model",
    "detection_model",
    "stt_model",
    "tts_model",
    "reflex_hz",
    "deliberate_hz",
    "deliberate_frames",
    "deliberate_max_frame_age_s",
    "deliberate_max_decision_age_s",
    "pending_drive_ttl_s",
    "deliberate_system_prompt",
    "deliberate_user_prompt_template",
    "cam_url",
    "grab_interval_s",
    "grab_stale_after_s",
    "grab_http_poll_s",
    "grab_http_timeout_s",
    "bridge_socket",
    "reflex_block_classes",
    "reflex_lane_half_width",
    "reflex_min_bottom_ratio",
    "reflex_steer_around",
    "reflex_arc_speed",
    "reflex_obstacle_enabled",
    "human_mode_task",
    "state_file",
    "task_file",
    "brain_state_file",
    "data_log_dir",
    "data_log_max_mb",
    "data_log_keep",
    "record_human_drive",
    "record_human_hz",
    "record_human_max_mb",
    "record_human_min_free_mb",
    "mcp_port",
)


@dataclass(frozen=True)
class AutoProfile:
    """AI drive limits (issue #31). The bridge is the enforcement layer;
    these are the values the brain clamps to as a UX mirror."""

    enabled: bool = True
    max_speed: int = 40
    max_steer: int = 255


@dataclass(frozen=True)
class Timeouts:
    """Per-call timeouts (seconds) for the LocalAI client (T2).

    ``chat_s`` is the short timeout for ``health()`` (the liveness probe) and
    other fast httpx endpoints.  ``vlm_chat_s`` is the dedicated timeout for
    the VLM ``chat()`` call — the 9B model takes ~7 s warm and much longer
    cold, so it needs a much longer timeout than the fast endpoints
    (issue #100).
    """

    chat_s: float = 5.0
    vlm_chat_s: float = 60.0
    detect_s: float = 1.0
    transcribe_s: float = 10.0
    speak_s: float = 10.0


@dataclass(frozen=True)
class BrainConfig:
    """Resolved brain configuration (defaults < brain.yaml < env)."""

    localai_base_url: str = "http://localai.local:8080/v1"
    localai_api_key: str = "sk-0123456789"  # LocalAI accepts any key
    vlm_model: str = "ornith-1.5-9b-obliterated-q4"  # benchmark best (issue #81, Q1)
    detection_model: str = "rfdetr-base"    # Q1 (#73) — detector (config-driven)
    stt_model: str = "whisper-1"        # Q3 (#73) — STT (confirmed deployed)
    tts_model: str = "qwen3-tts-0.6b-custom-voice"  # Q3 (#73) — TTS default (configurable)
    reflex_hz: int = 10                     # D3
    deliberate_hz: int = 1                  # conservative start (1-5 Hz)
    # --- deliberate loop (T5, #81) ---
    deliberate_frames: int = 4              # 1-4 frames per VLM call (A1: sequence)
    # issue #109: the deliberation loop skips the VLM call (and clears the
    # pending slot) when the newest *distinct* frame is older than this --
    # a frozen camera must not drive a "motion" decision. Must stay below
    # grab_stale_after_s (issue #140): FrameGrab returns no frames at that
    # age, so a larger value here can never trigger (load_config warns).
    # 2.5 s, not 2.0 (issue #140 fix 2): cam_low has ~2 s LL-HLS segments, so
    # frozen_s() normally climbs to ~2-2.5 s between bursts; 2.0 fired too often.
    deliberate_max_frame_age_s: float = 2.5
    # issue #140 (fix 1): a VLM proposal is dropped (slot cleared) when its
    # decision age -- VLM latency + the frame age when the frames were read --
    # exceeds this. Stops a late answer driving on very old frames.
    deliberate_max_decision_age_s: float = 15.0
    # issue #140: a pending *drive* older than this (seconds, monotonic clock
    # from the slot's set()) is expired by the reflex loop, which then idles
    # (drive 0 0). Pan/tilt are one-shot and are not subject to it.
    pending_drive_ttl_s: float = 2.0
    deliberate_system_prompt: str = DEFAULT_SYSTEM_PROMPT
    deliberate_user_prompt_template: str = DEFAULT_USER_PROMPT_TEMPLATE
    cam_url: str = "http://tankie.local:8888/cam_low/index.m3u8"  # D5 (LL-HLS)
    grab_interval_s: float = 0.2        # T3: how often FrameGrab polls the source
    grab_stale_after_s: float = 3.0     # T3: read_latest() -> None once a frame is this old
    grab_http_poll_s: float = 0.5       # T3: HTTPHLSSource playlist poll interval
    grab_http_timeout_s: float = 2.0    # T3: per-request timeout for the HTTP source
    bridge_socket: str = "/run/tankie/bridge.sock"
    # --- reflex loop (T4, #80) ---
    # Safety net geometry (A2: implemented but DISABLED by default until depth
    # (T15) lands; enable via reflex_obstacle_enabled: true for testing).
    reflex_block_classes: tuple = ("person", "car", "truck", "bus", "bicycle",
                                   "motorcycle", "dog", "cat", "horse")  # A1
    reflex_lane_half_width: float = 0.30   # A2: box center within +/-30% of image center x
    reflex_min_bottom_ratio: float = 0.70  # A2: box bottom below 70% of image height = "close"
    reflex_steer_around: int = 60          # A3: steer magnitude when avoiding (configurable)
    reflex_arc_speed: int = 40             # forward speed while arcing around a side obstacle (configurable)
    reflex_obstacle_enabled: bool = False  # A2: off until depth (T15); on = detection-only avoidance
    # --- control modes (#195) ---
    # On a drive-mode switch ai -> human: "cancel" clears the task, "pause"
    # keeps it (it resumes when drive goes back to ai). Either way the pending
    # action is cleared and the brain sends nothing while drive is human.
    human_mode_task: str = "cancel"
    # The bridge's live state file (tmpfs, issue #143); the post-mortem copy
    # is at /var/lib/tankie/state.json. Override to point elsewhere.
    state_file: str = "/run/tankie/state.json"
    # --- task file (T6, #82; Q5/A5: the cross-process task channel) ---
    # brain_cli.py / the MCP server write the task here; Brain polls it
    # into the in-memory TaskQueue each tick (one tiny read).
    task_file: str = "/var/lib/tankie/task.json"
    # --- live state snapshot (issue #210) ---
    # The brain writes Brain.state() here (atomic, at most every 500 ms, and
    # soon after a change). It is run-time data, so it lives on tmpfs (/run,
    # created by the serial installer's tmpfiles rule). The Pi UI and brain_cli
    # read it; it is stale (brain not running) after about 2 s. Must be absolute.
    brain_state_file: str = "/run/tankie/brain_state.json"
    data_log_dir: str = "/var/lib/tankie/brain"
    data_log_max_mb: int = 10
    data_log_keep: int = 5
    # --- human-drive recording (#196, A10: off by default) ---
    # While True AND drive mode is human, the brain stores a camera frame plus
    # the human's drive/camera state at record_human_hz, in
    # data_log_dir/human_drive.jsonl. Recording stops (and does not rotate)
    # once the files reach record_human_max_mb. See docs/ai-control.md.
    record_human_drive: bool = False
    record_human_hz: float = 2.0
    record_human_max_mb: int = 500
    # Recording pauses while the filesystem has less free space than this (the
    # SD card is shared with the state files and logs, #71/#143).
    record_human_min_free_mb: int = 200
    mcp_port: int = 9000
    auto_profile: AutoProfile = field(default_factory=AutoProfile)
    timeouts: Timeouts = field(default_factory=Timeouts)

    def to_dict(self) -> dict:
        return {
            **{name: getattr(self, name) for name in _SCALAR_FIELDS},
            "auto_profile": self.auto_profile.__dict__,
            "timeouts": self.timeouts.__dict__,
        }


def default_config_path() -> Path:
    """The repo-relative brain.yaml (raspberry_pi/conf/brain.yaml)."""
    return Path(__file__).resolve().parent.parent / "conf" / "brain.yaml"


def _read_yaml(path: Path) -> dict:
    """Load a YAML mapping. Missing/corrupt/non-dict -> {} (never crash)."""
    try:
        with open(path) as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _coerce_sub(data: dict, key: str, cls):
    """Build a nested dataclass from a YAML sub-dict, else defaults.

    Unknown keys inside the sub-dict are dropped (the loader is permissive;
    strictness lives in the Pydantic schemas, not the config).
    """
    sub = data.get(key)
    if not isinstance(sub, dict):
        return cls()
    valid = {f.name for f in cls.__dataclass_fields__.values()}
    return cls(**{k: v for k, v in sub.items() if k in valid})


def _coerce_scalar(name: str, value):
    """Coerce a string value (from env or YAML) to the field's declared type.

    Env vars are always strings; a numeric field (``grab_interval_s`` etc.)
    must end up as a number so comparisons like ``age > stale_after_s`` work.
    Non-strings and unparseable values are returned unchanged (the Pydantic
    schemas are the strict layer, not the config loader).
    """
    if not isinstance(value, str):
        return value
    target = type(getattr(BrainConfig, name, None))
    if target in (int, float):
        try:
            return target(value)
        except (TypeError, ValueError):
            return value
    return value


def _coerce_human_mode_task(value) -> str:
    """Normalise ``human_mode_task`` to ``cancel`` | ``pause`` (#195).

    Case and surrounding spaces are ignored. Any other value (including a
    non-string) falls back to ``cancel``, the default, with a warning.
    """
    if isinstance(value, str) and value.strip().lower() in HUMAN_MODE_TASK_CHOICES:
        return value.strip().lower()
    logger.warning("human_mode_task=%r is not one of %s; using 'cancel'",
                   value, "|".join(HUMAN_MODE_TASK_CHOICES))
    return "cancel"


def _coerce_bool(name: str, value):
    """Coerce a string (from env) to bool for a boolean field.

    YAML already yields real booleans; only env-var strings need parsing.
    Unrecognised strings are returned unchanged (permissive loader).
    """
    if not isinstance(value, str):
        return value
    if name in _BOOL_FIELDS:
        if value.strip().lower() in ("1", "true", "yes", "on"):
            return True
        if value.strip().lower() in ("0", "false", "no", "off"):
            return False
    return value


_BOOL_FIELDS = ("reflex_obstacle_enabled", "record_human_drive")


def _coerce_record_human(values: dict) -> None:
    """Validate the human-drive recording keys in place (#196).

    ``record_human_drive`` must be a real bool: anything else (a typo such as
    ``"maybe"``) means off, with a warning, so it can never turn recording on.
    ``record_human_hz`` must be in (0, RECORD_HUMAN_HZ_MAX] and
    ``record_human_max_mb`` a positive integer; otherwise the default is used.
    """
    defaults = BrainConfig()

    enabled = values.get("record_human_drive")
    if not isinstance(enabled, bool):
        if enabled is not None:
            logger.warning("record_human_drive=%r is not a boolean; recording stays off",
                           enabled)
        enabled = False
    values["record_human_drive"] = enabled

    hz = values.get("record_human_hz")
    try:
        hz_f = float(hz) if not isinstance(hz, bool) else float("nan")
    except (TypeError, ValueError):
        hz_f = float("nan")
    if not (0.0 < hz_f <= RECORD_HUMAN_HZ_MAX):  # also rejects NaN
        logger.warning("record_human_hz=%r must be in (0, %g]; using %g",
                       hz, RECORD_HUMAN_HZ_MAX, defaults.record_human_hz)
        hz_f = defaults.record_human_hz
    values["record_human_hz"] = hz_f

    mb = values.get("record_human_max_mb")
    if isinstance(mb, str):
        try:
            mb = int(mb.strip())
        except ValueError:
            pass
    if isinstance(mb, bool) or not isinstance(mb, int) or mb < 1:
        logger.warning("record_human_max_mb=%r must be a positive integer; using %d",
                       values.get("record_human_max_mb"), defaults.record_human_max_mb)
        mb = defaults.record_human_max_mb
    values["record_human_max_mb"] = mb

    floor = values.get("record_human_min_free_mb")
    if isinstance(floor, str):
        try:
            floor = int(floor.strip())
        except ValueError:
            pass
    if isinstance(floor, bool) or not isinstance(floor, int) or floor < 0:
        logger.warning("record_human_min_free_mb=%r must be an integer >= 0; using %d",
                       values.get("record_human_min_free_mb"),
                       defaults.record_human_min_free_mb)
        floor = defaults.record_human_min_free_mb
    values["record_human_min_free_mb"] = floor


def _coerce_seconds(values: dict, key: str, upper: float) -> None:
    """Validate a seconds field in place: a finite number in (0, upper].

    Anything else (a string that does not parse, a bool, zero, negative, too
    large) falls back to the field's default, with a warning. Zero is rejected:
    it would expire every drive / drop every decision before it could run.
    """
    value = values.get(key)
    default = getattr(BrainConfig(), key)
    num = None
    if not isinstance(value, bool):
        try:
            num = float(value)
        except (TypeError, ValueError):
            num = None
    if num is not None and math.isfinite(num) and 0.0 < num <= upper:
        values[key] = num
        return
    logger.warning("%s=%r must be in (0, %g] seconds; using %g", key, value, upper, default)
    values[key] = default


def _coerce_pending_drive_ttl(values: dict) -> None:
    """Validate ``pending_drive_ttl_s`` in place (issue #140)."""
    _coerce_seconds(values, "pending_drive_ttl_s", PENDING_DRIVE_TTL_MAX_S)


def _coerce_deliberate_max_decision_age(values: dict) -> None:
    """Validate ``deliberate_max_decision_age_s`` in place (issue #140, fix 1)."""
    _coerce_seconds(values, "deliberate_max_decision_age_s",
                    DELIBERATE_MAX_DECISION_AGE_MAX_S)


def _warn_if_frame_age_guard_unreachable(values: dict) -> None:
    """Warn when ``deliberate_max_frame_age_s`` can never trigger (issue #140).

    FrameGrab reports no frames once a frame is ``grab_stale_after_s`` old, so
    the deliberation frame-age check only runs when its own threshold is
    below that. Warning only: the value is kept as the operator set it.
    """
    try:
        max_age = float(values.get("deliberate_max_frame_age_s"))
        stale = float(values.get("grab_stale_after_s"))
    except (TypeError, ValueError):
        return  # not numbers: the consumers already fall back; nothing to compare
    if max_age >= stale:
        logger.warning(
            "deliberate_max_frame_age_s=%g is not below grab_stale_after_s=%g: "
            "the frame-age guard can never trigger (frames are already dropped at "
            "%g s); set deliberate_max_frame_age_s below grab_stale_after_s",
            max_age, stale, stale)


def _coerce_brain_state_file(values: dict) -> None:
    """Validate ``brain_state_file`` in place (issue #210).

    It must be an absolute path string (a relative one would depend on the
    working directory). Anything else falls back to the default, with a warning.
    """
    value = values.get("brain_state_file")
    if isinstance(value, str) and value.strip() and os.path.isabs(value.strip()):
        values["brain_state_file"] = value.strip()
        return
    default = BrainConfig().brain_state_file
    logger.warning("brain_state_file=%r must be an absolute path; using %s", value, default)
    values["brain_state_file"] = default


def _coerce_block_classes(value) -> tuple:
    """Normalise the reflex block-class list (YAML list / env string / tuple).

    Order is preserved, non-strings and blank entries dropped. A non-list
    value falls back to the built-in default tuple (the loader is permissive;
    strictness lives in the Pydantic schemas).
    """
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")]
    if not isinstance(value, (list, tuple)):
        return BrainConfig().reflex_block_classes
    out = []
    for v in value:
        if isinstance(v, str) and v.strip() and v.strip() not in out:
            out.append(v.strip())
    return tuple(out)


def load_config(path: Optional[Path] = None, *, env: Optional[Mapping] = None) -> BrainConfig:
    """Resolve the brain config.

    ``path`` is the brain.yaml to read. When omitted, ``TANKIE_BRAIN_CONFIG``
    (issue #191: the systemd unit sets it to /etc/tankie/brain.yaml) is used,
    else the repo-relative one.
    ``env`` is the environment mapping for overrides (defaults to
    ``os.environ``; inject a dict in tests to avoid touching the real env).
    """
    if env is None:
        env = os.environ
    if path is None:
        path = env.get("TANKIE_BRAIN_CONFIG") or default_config_path()
    data = _read_yaml(Path(path))

    for key, why in _REMOVED_KEYS.items():
        if key in data:
            logger.warning("brain.yaml: %s is removed and ignored: %s", key, why)
    for env_name in _REMOVED_ENV:
        if env.get(env_name):
            logger.warning("environment: %s is removed and ignored "
                           "(superseded by the bridge control modes, #195)", env_name)

    base = BrainConfig()  # 3) built-in defaults
    values = {name: getattr(base, name) for name in _SCALAR_FIELDS}

    # 2) brain.yaml overrides (only present, non-None keys)
    for name in _SCALAR_FIELDS:
        if name in data and data[name] is not None:
            values[name] = data[name]

    # 1) env vars override both (coerced to the field's type)
    for env_name, field_name in _ENV_OVERRIDES.items():
        val = env.get(env_name)
        if val is not None and val != "":
            values[field_name] = _coerce_scalar(field_name, val)

    values["reflex_block_classes"] = _coerce_block_classes(
        values.get("reflex_block_classes"))
    values["reflex_obstacle_enabled"] = _coerce_bool(
        "reflex_obstacle_enabled", values.get("reflex_obstacle_enabled"))
    values["human_mode_task"] = _coerce_human_mode_task(values.get("human_mode_task"))
    values["record_human_drive"] = _coerce_bool(
        "record_human_drive", values.get("record_human_drive"))
    _coerce_record_human(values)
    _coerce_brain_state_file(values)
    _coerce_pending_drive_ttl(values)
    _coerce_deliberate_max_decision_age(values)
    _warn_if_frame_age_guard_unreachable(values)

    return BrainConfig(
        **values,
        auto_profile=_coerce_sub(data, "auto_profile", AutoProfile),
        timeouts=_coerce_sub(data, "timeouts", Timeouts),
    )
