"""Config keys for the control tab: on_driver_disconnect and task_file (issue #198)."""

import pytest

from ui.config import ConfigError, load_config


def _write(tmp_path, text):
    path = tmp_path / "ui.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_defaults_stay_human_and_use_the_brain_task_file(tmp_path):
    cfg = load_config(_write(tmp_path, "port: 8090\n"))
    assert cfg.on_driver_disconnect == "stay_human"
    assert cfg.task_file == "/var/lib/tankie/task.json"


def test_missing_file_uses_the_same_defaults(tmp_path):
    cfg = load_config(str(tmp_path / "absent.yaml"))
    assert cfg.on_driver_disconnect == "stay_human"


def test_switch_to_ai_is_accepted(tmp_path):
    cfg = load_config(_write(tmp_path, "on_driver_disconnect: switch_to_ai\n"))
    assert cfg.on_driver_disconnect == "switch_to_ai"


@pytest.mark.parametrize("value", ["ai", "Stay_Human", "", "1", "null"])
def test_unknown_disconnect_policy_is_rejected(tmp_path, value):
    path = _write(tmp_path, f"on_driver_disconnect: {value!r}\n")
    with pytest.raises(ConfigError, match="on_driver_disconnect"):
        load_config(path)


def test_task_file_must_be_a_non_empty_string(tmp_path):
    with pytest.raises(ConfigError, match="task_file"):
        load_config(_write(tmp_path, "task_file: ''\n"))
    with pytest.raises(ConfigError, match="task_file"):
        load_config(_write(tmp_path, "task_file: [a]\n"))
    cfg = load_config(_write(tmp_path, "task_file: /tmp/x/task.json\n"))
    assert cfg.task_file == "/tmp/x/task.json"
