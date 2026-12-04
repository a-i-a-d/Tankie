"""Password hashing, credential checks, config writes and the set-password CLI."""

import base64
import io
import os

import pytest
import yaml

from ui import __main__ as ui_main
from ui.auth import check_credentials, hash_password, validate_new_password, verify_password
from ui.config import DEFAULT_PASSWORD, UIConfig, load_config, write_auth


def _basic(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def test_hash_round_trip_and_salt():
    h1 = hash_password("correct horse")
    h2 = hash_password("correct horse")
    assert h1 != h2  # random salt
    assert h1.startswith("scrypt$")
    assert "correct horse" not in h1
    assert verify_password("correct horse", h1)
    assert verify_password("correct horse", h2)
    assert not verify_password("wrong horse", h1)


@pytest.mark.parametrize("bad", ["", "scrypt$1$2$3", "bcrypt$16384$8$1$00$00", "scrypt$x$8$1$zz$zz", "garbage"])
def test_malformed_hash_fails_closed(bad):
    assert verify_password("anything", bad) is False


def test_validate_new_password_bounds():
    validate_new_password("12345678")
    with pytest.raises(ValueError):
        validate_new_password("short")
    with pytest.raises(ValueError):
        validate_new_password("x" * 257)


def test_default_credentials_apply_without_stored_hash():
    cfg = UIConfig()
    assert cfg.uses_default_password
    assert check_credentials(cfg, "Tankie", DEFAULT_PASSWORD)
    assert not check_credentials(cfg, "Tankie", "nope")
    assert not check_credentials(cfg, "someone", DEFAULT_PASSWORD)


def test_stored_hash_replaces_default(tmp_path):
    path = tmp_path / "ui.yaml"
    write_auth(str(path), password="new-secret-1")
    cfg = load_config(str(path))
    assert not cfg.uses_default_password
    assert check_credentials(cfg, "Tankie", "new-secret-1")
    assert not check_credentials(cfg, "Tankie", DEFAULT_PASSWORD)


def test_write_auth_stores_hash_not_plaintext(tmp_path):
    path = tmp_path / "ui.yaml"
    path.write_text("port: 9000\nauth:\n  username: Tankie\n", encoding="utf-8")
    write_auth(str(path), password="plain-text-pw-42", username="robot")
    text = path.read_text(encoding="utf-8")
    assert "plain-text-pw-42" not in text
    data = yaml.safe_load(text)
    assert data["port"] == 9000  # other keys kept
    assert data["auth"]["username"] == "robot"
    assert data["auth"]["password_hash"].startswith("scrypt$")
    assert verify_password("plain-text-pw-42", data["auth"]["password_hash"])



def test_set_password_cli_writes_hash_from_stdin(tmp_path, monkeypatch, capsys):
    path = tmp_path / "ui.yaml"
    monkeypatch.setattr("sys.stdin", io.StringIO("cli-secret-99\n"))
    rc = ui_main.main(["--config", str(path), "set-password", "--password-stdin"])
    assert rc == 0
    text = path.read_text(encoding="utf-8")
    assert "cli-secret-99" not in text
    assert "cli-secret-99" not in capsys.readouterr().out
    cfg = load_config(str(path))
    assert check_credentials(cfg, "Tankie", "cli-secret-99")


def test_set_password_cli_rejects_short_password(tmp_path, monkeypatch, capsys):
    path = tmp_path / "ui.yaml"
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    rc = ui_main.main(["--config", str(path), "set-password", "--password-stdin"])
    assert rc == 2
    assert not path.exists()  # nothing written on a rejected password
    assert "at least 8" in capsys.readouterr().err


def test_load_config_missing_file_uses_defaults(tmp_path):
    cfg = load_config(str(tmp_path / "absent.yaml"))
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 8090
    assert cfg.bridge_socket == "/run/tankie/bridge.sock"
    assert cfg.username == "Tankie"
    assert cfg.uses_default_password


def test_load_config_env_override(tmp_path, monkeypatch):
    path = tmp_path / "from-env.yaml"
    path.write_text("port: 9123\n", encoding="utf-8")
    monkeypatch.setenv("TANKIE_UI_CONFIG", str(path))
    assert load_config().port == 9123


@pytest.mark.parametrize("body", ["port: 0\n", "port: 70000\n", "port: \"80\"\n", "bridge_timeout_s: 0\n", "- a\n- b\n", "auth: [x]\n", "host: ''\n"])
def test_load_config_rejects_bad_values(tmp_path, body):
    from ui.config import ConfigError

    path = tmp_path / "bad.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(str(path))


def test_write_auth_keeps_existing_file_mode(tmp_path):
    path = tmp_path / "ui.yaml"
    path.write_text("port: 8090\n", encoding="utf-8")
    os.chmod(path, 0o600)
    write_auth(str(path), password="mode-keep-pass")
    assert (path.stat().st_mode & 0o777) == 0o600


# --- username and password validation (issue #197) --------------------------

@pytest.mark.parametrize("bad", ["ro:bot", "bad\nname", "bad\tname", "x\x7f", "   ", "a" * 65])
def test_write_auth_rejects_bad_username_and_writes_nothing(tmp_path, bad):
    path = tmp_path / "ui.yaml"
    with pytest.raises(ValueError):
        write_auth(str(path), password="valid-pass-1", username=bad)
    assert not path.exists()


def test_write_auth_accepts_64_char_username(tmp_path):
    path = tmp_path / "ui.yaml"
    write_auth(str(path), password="valid-pass-1", username="u" * 64)
    assert load_config(str(path)).username == "u" * 64


def test_write_auth_rejects_short_password_and_leaves_file(tmp_path):
    path = tmp_path / "ui.yaml"
    path.write_text("port: 8090\n", encoding="utf-8")
    with pytest.raises(ValueError, match="at least 8"):
        write_auth(str(path), password="short")
    assert path.read_text(encoding="utf-8") == "port: 8090\n"


def test_load_config_rejects_stored_username_with_colon(tmp_path):
    from ui.config import ConfigError

    path = tmp_path / "ui.yaml"
    path.write_text(yaml.safe_dump({"auth": {"username": "ro:bot"}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="':'"):
        load_config(str(path))


def test_set_password_cli_shows_username_error(tmp_path, monkeypatch, capsys):
    path = tmp_path / "ui.yaml"
    monkeypatch.setattr("sys.stdin", io.StringIO("cli-secret-99\n"))
    rc = ui_main.main(["--config", str(path), "set-password", "--password-stdin", "--username", "a:b"])
    assert rc == 2
    assert not path.exists()
    assert "':'" in capsys.readouterr().err
