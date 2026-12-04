"""Drift guard: the Pi UI config tab (issue #199) must match the real loaders.

The UI validates with its own small schema (``raspberry_pi/ui/settings.py``), so
it does not import the brain or the bridge. This test runs in the brain venv and
checks that the schema still agrees with:

* ``brain/config.py``: the default of every editable key, and the human_mode_task choices;
* ``serial_bridge/bridge.py``: ``DEFAULTS`` and ``CONTROL_MODES`` (read with ``ast``,
  so the bridge module is not imported);
* ``conf/brain.yaml`` and ``conf/serial_bridge.yaml``: the shipped templates hold
  the same values as the defaults, and they pass validation.

If one of these fails, change ``ui/settings.py`` (and the form in
``ui/static/index.html``) to match, or the other way round, on purpose.
"""

import ast
from pathlib import Path

import pytest
import yaml

from brain import config as brain_config
from ui.config import (
    DEFAULT_BRAIN_STATE_FILE,
    DEFAULT_ON_DRIVER_DISCONNECT,
    ON_DRIVER_DISCONNECT_CHOICES,
)
from ui.settings import BRAIN_FIELDS, BRIDGE_FIELDS, UI_FIELDS, validate_values

REPO = Path(__file__).resolve().parents[2]
BRIDGE_PY = REPO / "raspberry_pi" / "serial_bridge" / "bridge.py"
CONF_BRAIN = REPO / "raspberry_pi" / "conf" / "brain.yaml"
CONF_BRIDGE = REPO / "raspberry_pi" / "conf" / "serial_bridge.yaml"


def _module_literal(path: Path, name: str):
    """The literal value assigned to module-level ``name``, without importing ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} is not a literal assignment in {path.name}")


def _dig(data, dotted):
    """Value at a dotted path in a dict, or a dataclass-like object."""
    node = data
    for part in dotted.split("."):
        if isinstance(node, dict):
            if part not in node:
                raise KeyError(dotted)
            node = node[part]
        else:
            if not hasattr(node, part):
                raise KeyError(dotted)
            node = getattr(node, part)
    return node


BRIDGE_DEFAULTS = _module_literal(BRIDGE_PY, "DEFAULTS")
BRIDGE_MODES = _module_literal(BRIDGE_PY, "CONTROL_MODES")


def _assert_default_matches(spec, actual, name):
    if spec.kind == "bool":
        assert isinstance(actual, bool), name
    elif spec.kind == "int":
        assert isinstance(actual, int) and not isinstance(actual, bool), name
    elif spec.kind == "float":
        assert isinstance(actual, (int, float)) and not isinstance(actual, bool), name
    elif spec.kind == "str":
        assert isinstance(actual, str), name
    assert actual == spec.default, f"{name}: UI default {spec.default!r} != real default {actual!r}"


# --- brain -------------------------------------------------------------------

def test_brain_keys_exist_in_the_brain_config_with_the_same_default():
    real = brain_config.BrainConfig()
    for name, spec in BRAIN_FIELDS.items():
        try:
            actual = _dig(real, name)
        except KeyError:
            pytest.fail(f"{name} is not a BrainConfig field")
        _assert_default_matches(spec, actual, name)


def test_brain_human_mode_task_choices_match():
    assert BRAIN_FIELDS["human_mode_task"].choices == brain_config.HUMAN_MODE_TASK_CHOICES


def test_brain_recording_keys_are_in_the_brain_form():
    for name in ("record_human_drive", "record_human_hz", "record_human_max_mb",
                 "record_human_min_free_mb"):
        assert name in BRAIN_FIELDS, name


def test_recording_ui_bounds_are_accepted_by_the_brain():
    """Every bound the UI allows must pass the brain's own checks (and the defaults too)."""
    for name, spec in BRAIN_FIELDS.items():
        if not name.startswith("record_human_") or name == "record_human_drive":
            continue
        for bound in (spec.lo, spec.hi):
            values = {"record_human_hz": 2.0, "record_human_max_mb": 500,
                      "record_human_min_free_mb": 200}
            values[name] = bound
            brain_config._coerce_record_human(values)
            assert values[name] == bound, f"brain rejects the UI bound {name}={bound!r}"


def test_pending_drive_ttl_ui_bounds_are_accepted_by_the_brain():
    """#140: every bound the UI allows passes the brain's own check, unchanged."""
    spec = BRAIN_FIELDS["pending_drive_ttl_s"]
    for bound in (spec.lo, spec.hi):
        values = {"pending_drive_ttl_s": bound}
        brain_config._coerce_pending_drive_ttl(values)
        assert values["pending_drive_ttl_s"] == bound, f"brain rejects UI bound {bound!r}"
    assert spec.lo > 0 and spec.hi <= brain_config.PENDING_DRIVE_TTL_MAX_S


def test_deliberate_max_decision_age_ui_bounds_are_accepted_by_the_brain():
    """#140 (fix 1): every bound the UI allows passes the brain's own check, unchanged."""
    spec = BRAIN_FIELDS["deliberate_max_decision_age_s"]
    for bound in (spec.lo, spec.hi):
        values = {"deliberate_max_decision_age_s": bound}
        brain_config._coerce_deliberate_max_decision_age(values)
        assert values["deliberate_max_decision_age_s"] == bound, f"brain rejects UI bound {bound!r}"
    assert spec.lo > 0 and spec.hi <= brain_config.DELIBERATE_MAX_DECISION_AGE_MAX_S


def test_recording_ui_bounds_are_inside_the_brain_limits():
    hz = BRAIN_FIELDS["record_human_hz"]
    assert 0 < hz.lo and hz.hi <= brain_config.RECORD_HUMAN_HZ_MAX
    assert BRAIN_FIELDS["record_human_max_mb"].lo >= 1
    assert BRAIN_FIELDS["record_human_min_free_mb"].lo >= 0


def test_brain_state_file_default_matches_the_ui_reader():
    assert DEFAULT_BRAIN_STATE_FILE == brain_config.BrainConfig().brain_state_file


# --- bridge ------------------------------------------------------------------

def test_bridge_keys_exist_in_bridge_defaults_with_the_same_default():
    for name, spec in BRIDGE_FIELDS.items():
        try:
            actual = _dig(BRIDGE_DEFAULTS, name)
        except KeyError:
            pytest.fail(f"{name} is not in serial_bridge bridge.py DEFAULTS")
        _assert_default_matches(spec, actual, name)


def test_bridge_mode_choices_match_the_bridge():
    assert set(BRIDGE_FIELDS["control_start.drive"].choices) == set(BRIDGE_MODES)
    assert set(BRIDGE_FIELDS["control_start.camera"].choices) == set(BRIDGE_MODES)


# --- ui ----------------------------------------------------------------------

def test_ui_on_driver_disconnect_matches_the_ui_config():
    spec = UI_FIELDS["on_driver_disconnect"]
    assert spec.choices == ON_DRIVER_DISCONNECT_CHOICES
    assert spec.default == DEFAULT_ON_DRIVER_DISCONNECT


# --- shipped templates ---------------------------------------------------------

def _template_values(path: Path, fields) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    out = {}
    for name in fields:
        node = data
        for part in name.split("."):
            node = node[part]
        out[name] = node
    return out


def test_brain_template_has_the_defaults_and_passes_validation():
    values = _template_values(CONF_BRAIN, BRAIN_FIELDS)
    assert validate_values("brain", values) == values
    for name, spec in BRAIN_FIELDS.items():
        assert values[name] == spec.default, name
    assert values["record_human_drive"] is False     # #196: off by default


def test_bridge_template_has_the_defaults_and_passes_validation():
    values = _template_values(CONF_BRIDGE, BRIDGE_FIELDS)
    assert validate_values("bridge", values) == values
    for name, spec in BRIDGE_FIELDS.items():
        assert values[name] == spec.default, name
