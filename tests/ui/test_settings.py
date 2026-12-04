"""Schema and file merge for the config tab (issue #199)."""

import math

import pytest
import yaml

from ui.config import ConfigError
from ui.settings import (
    BRAIN_FIELDS,
    BRIDGE_FIELDS,
    Field,
    SettingsError,
    read_group,
    restart_message,
    validate_values,
    write_group,
)


@pytest.mark.parametrize("value", [1, 50, 10])
def test_int_within_range_is_accepted(value):
    assert validate_values("brain", {"reflex_hz": value}) == {"reflex_hz": value}


@pytest.mark.parametrize("value", [0, 51, -3, 2.0, "5", None, True, math.nan])
def test_int_rejects_out_of_range_strings_floats_bools(value):
    with pytest.raises(SettingsError) as exc:
        validate_values("brain", {"reflex_hz": value})
    assert "reflex_hz" in exc.value.errors


def test_float_is_normalised_and_rejects_non_finite_and_bool():
    assert validate_values("brain", {"timeouts.chat_s": 3}) == {"timeouts.chat_s": 3.0}
    for bad in (math.inf, -math.inf, math.nan, True, "3"):
        with pytest.raises(SettingsError):
            validate_values("brain", {"timeouts.chat_s": bad})


def test_bool_fields_take_only_real_booleans():
    assert validate_values("bridge", {"maintenance_start": True}) == {"maintenance_start": True}
    for bad in (1, 0, "true", None):
        with pytest.raises(SettingsError):
            validate_values("bridge", {"maintenance_start": bad})


def test_enum_fields_take_only_listed_choices():
    with pytest.raises(SettingsError) as exc:
        validate_values("bridge", {"control_start.drive": "AI"})  # case matters
    assert exc.value.errors["control_start.drive"] == "must be one of: ai, human"


def test_string_pattern_blocks_shell_and_control_characters():
    assert validate_values("brain", {"vlm_model": "org/model:v1.5+q4"})
    for bad in ("", " ", "a b", "a\nb", "x" * 129, "$(id)", "-leading"):
        with pytest.raises(SettingsError):
            validate_values("brain", {"vlm_model": bad})


def test_unknown_names_are_reported_together_with_bad_values():
    with pytest.raises(SettingsError) as exc:
        validate_values("brain", {"reflex_hz": 0, "serial_port": "/dev/x", "vlm_model": "ok"})
    assert exc.value.errors == {
        "reflex_hz": "must be a whole number from 1 to 50",
        "serial_port": "unknown setting",
    }


def test_restart_messages():
    assert restart_message("brain") == (
        "saved; restart tankie-brain to apply (sudo systemctl restart tankie-brain)")
    assert "tankie-serial" in restart_message("bridge")
    assert restart_message("ui") is None


def test_read_group_uses_defaults_for_missing_and_bad_values(tmp_path):
    path = tmp_path / "brain.yaml"
    path.write_text("reflex_hz: '99'\ntimeouts: 7\n", encoding="utf-8")
    values = read_group(path, "brain")
    assert values["reflex_hz"] == BRAIN_FIELDS["reflex_hz"].default
    assert values["timeouts.chat_s"] == 5.0
    assert values["timeouts.vlm_chat_s"] == 60.0
    assert read_group(tmp_path / "absent.yaml", "bridge")["auto_profile.max_speed"] == 40


def test_write_group_merges_into_nested_keys_and_keeps_siblings(tmp_path):
    path = tmp_path / "brain.yaml"
    path.write_text("timeouts:\n  chat_s: 2.0\n  speak_s: 9\nextra: keep\n", encoding="utf-8")
    write_group(path, "brain", {"timeouts.vlm_chat_s": 120.0})
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data == {"timeouts": {"chat_s": 2.0, "speak_s": 9, "vlm_chat_s": 120.0}, "extra": "keep"}


def test_write_group_refuses_invalid_values_and_leaves_the_file_alone(tmp_path):
    path = tmp_path / "serial_bridge.yaml"
    path.write_text("baud: 921600\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        write_group(path, "bridge", {"auto_profile.max_speed": 999, "maintenance_start": True})
    assert path.read_text(encoding="utf-8") == "baud: 921600\n"


def test_write_group_refuses_an_unreadable_existing_file(tmp_path):
    path = tmp_path / "brain.yaml"
    path.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        write_group(path, "brain", {"reflex_hz": 3})
    assert path.read_text(encoding="utf-8") == "- just\n- a list\n"


def test_write_group_creates_the_file_with_group_mode(tmp_path):
    path = tmp_path / "ui.yaml"
    write_group(path, "ui", {"on_driver_disconnect": "switch_to_ai"})
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"on_driver_disconnect": "switch_to_ai"}
    assert oct(path.stat().st_mode & 0o777) == "0o640"


def test_field_check_is_pure():
    f = Field("enum", "a", choices=("a", "b"))
    assert f.check("b") == ("b", None)
    assert f.check("c")[0] is None
    assert BRIDGE_FIELDS["human_profile.max_speed"].default == 255
