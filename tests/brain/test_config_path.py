"""Config file location (issue #191): ``TANKIE_BRAIN_CONFIG`` selects brain.yaml.

The systemd unit (``tankie-brain.service``) runs ``python3 -m brain`` from the
installed package, where the repo-relative ``conf/brain.yaml`` does not exist,
so the unit points the brain at ``/etc/tankie/brain.yaml`` through this env var.
"""

from pathlib import Path

from brain.config import load_config


def _write(path: Path, vlm: str) -> Path:
    path.write_text(f"vlm_model: {vlm}\n")
    return path


def test_env_var_selects_config_file(tmp_path):
    y = _write(tmp_path / "brain.yaml", "from-etc")
    cfg = load_config(env={"TANKIE_BRAIN_CONFIG": str(y)})
    assert cfg.vlm_model == "from-etc"


def test_explicit_path_wins_over_env_var(tmp_path):
    env_yaml = _write(tmp_path / "env.yaml", "from-env")
    arg_yaml = _write(tmp_path / "arg.yaml", "from-arg")
    cfg = load_config(path=arg_yaml, env={"TANKIE_BRAIN_CONFIG": str(env_yaml)})
    assert cfg.vlm_model == "from-arg"


def test_empty_env_var_falls_back_to_default_path():
    # An empty value must not point the loader at "" (cwd); the repo conf is used.
    cfg = load_config(env={"TANKIE_BRAIN_CONFIG": ""})
    assert cfg.state_file == "/var/lib/tankie/state.json"


def test_missing_env_file_falls_back_to_defaults(tmp_path):
    # Never crash on config: a missing file gives the built-in defaults.
    cfg = load_config(env={"TANKIE_BRAIN_CONFIG": str(tmp_path / "nope.yaml")})
    assert cfg.vlm_model == "ornith-1.5-9b-obliterated-q4"
