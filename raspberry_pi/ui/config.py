"""Configuration for the Pi UI (issue #197).

Source: a YAML file, ``/etc/tankie/ui.yaml`` by default. The path can be
overridden with the ``TANKIE_UI_CONFIG`` environment variable (or the
``--config`` CLI flag, which wins). A missing file is not an error: the
built-in defaults apply, so the UI still starts on a fresh system.

Layout (see ``conf/ui.yaml``)::

    host: 0.0.0.0
    port: 8090
    bridge_socket: /run/tankie/bridge.sock
    bridge_timeout_s: 1.0
    on_driver_disconnect: stay_human  # or switch_to_ai (issue #198)
    task_file: /var/lib/tankie/task.json
    brain_state_file: /run/tankie/brain_state.json   # the brain's live state (#210)
    auth:
      username: Tankie
      password_hash: scrypt$...     # written by `set-password`; absent = default

The file holds a password hash, never the plain password. ``write_auth``
is the one place that writes credentials; the config tab (#199) reuses it.
Brain and bridge settings are written by ``settings.py``, through the same
atomic writer (``atomic_write_yaml``).
"""

from __future__ import annotations

import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

__all__ = [
    "ConfigError",
    "UIConfig",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_USERNAME",
    "DEFAULT_PASSWORD",
    "ON_DRIVER_DISCONNECT_CHOICES",
    "FILE_WRITE_LOCK",
    "resolve_config_path",
    "validate_username",
    "load_config",
    "write_auth",
]

DEFAULT_CONFIG_PATH = "/etc/tankie/ui.yaml"
DEFAULT_USERNAME = "Tankie"
# Shipped default (issue #197, D19). The UI logs a warning while it is in use.
DEFAULT_PASSWORD = "Tankie"
DEFAULT_HOST = "0.0.0.0"
# 8090: 8080 is the LocalAI API default in this repo (brain config) and the
# ESP config portal; mediamtx uses 8554/8888/8889/8189/9997/1935.
DEFAULT_PORT = 8090
DEFAULT_BRIDGE_SOCKET = "/run/tankie/bridge.sock"
DEFAULT_BRIDGE_TIMEOUT_S = 1.0
# Issue #198: what the bridge does when the driver's browser goes away. The
# bridge is always stopped first; "stay_human" keeps drive in human mode (AI
# locked out), "switch_to_ai" then hands drive back to the AI.
ON_DRIVER_DISCONNECT_CHOICES = ("stay_human", "switch_to_ai")
DEFAULT_ON_DRIVER_DISCONNECT = "stay_human"
# Same file as the brain's task_file (conf/brain.yaml); the UI writes it the way
# `brain_cli task` does.
DEFAULT_TASK_FILE = "/var/lib/tankie/task.json"
# Same file as the brain's brain_state_file (brain/config.py): the brain writes
# its live state here (tmpfs), and the control tab reads it (issue #210).
DEFAULT_BRAIN_STATE_FILE = "/run/tankie/brain_state.json"
_MAX_USERNAME_LEN = 64
# Serialises read-modify-write of the UI-owned files (ui.yaml, brain.yaml,
# serial_bridge.yaml) inside this process: two saves at once must not lose keys
# or the password hash. Taken by write_auth and settings.write_group.
FILE_WRITE_LOCK = threading.Lock()


class ConfigError(ValueError):
    """The config file exists but is not usable (bad YAML or a bad value)."""


@dataclass(frozen=True)
class UIConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    bridge_socket: str = DEFAULT_BRIDGE_SOCKET
    bridge_timeout_s: float = DEFAULT_BRIDGE_TIMEOUT_S
    on_driver_disconnect: str = DEFAULT_ON_DRIVER_DISCONNECT
    task_file: str = DEFAULT_TASK_FILE
    brain_state_file: str = DEFAULT_BRAIN_STATE_FILE
    username: str = DEFAULT_USERNAME
    # None means "no credentials stored": the default password applies.
    password_hash: Optional[str] = None
    source: str = field(default="defaults", compare=False)

    @property
    def uses_default_password(self) -> bool:
        return self.password_hash is None


def validate_username(username: str) -> None:
    """Raise ``ValueError`` if ``username`` cannot be used for Basic auth.

    Basic auth splits ``user:password`` at the first colon, so a colon in the
    username would make the account impossible to log into. Control characters
    are refused for the same kind of reason (log lines, headers).
    """
    if not username.strip():
        raise ValueError("username must not be empty")
    if len(username) > _MAX_USERNAME_LEN:
        raise ValueError(f"username must be at most {_MAX_USERNAME_LEN} characters")
    if ":" in username:
        raise ValueError("username must not contain ':' (Basic auth cannot log it in)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in username):
        raise ValueError("username must not contain control characters")


def resolve_config_path(explicit: Optional[str] = None) -> str:
    """``explicit`` (CLI flag) > ``TANKIE_UI_CONFIG`` > ``/etc/tankie/ui.yaml``."""
    if explicit:
        return explicit
    return os.environ.get("TANKIE_UI_CONFIG") or DEFAULT_CONFIG_PATH


def _read_mapping(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return raw


def _as_str(data: dict, key: str, default: str, where: str) -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}{key}: must be a non-empty string")
    return value


def _checked_username(auth: dict, resolved: Path) -> str:
    username = _as_str(auth, "username", DEFAULT_USERNAME, f"{resolved}: auth.")
    try:
        validate_username(username)
    except ValueError as exc:
        raise ConfigError(f"{resolved}: auth.username: {exc}") from exc
    return username


def load_config(path: Optional[str] = None) -> UIConfig:
    """Load the UI config. ``path=None`` uses :func:`resolve_config_path`."""
    resolved = Path(resolve_config_path(path))
    if not resolved.exists():
        return UIConfig()
    data = _read_mapping(resolved)

    port = data.get("port", DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(f"{resolved}: port must be an integer 1-65535")

    timeout = data.get("bridge_timeout_s", DEFAULT_BRIDGE_TIMEOUT_S)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not 0.05 <= float(timeout) <= 10:
        raise ConfigError(f"{resolved}: bridge_timeout_s must be a number 0.05-10")

    on_disconnect = data.get("on_driver_disconnect", DEFAULT_ON_DRIVER_DISCONNECT)
    if on_disconnect not in ON_DRIVER_DISCONNECT_CHOICES:
        raise ConfigError(
            f"{resolved}: on_driver_disconnect must be one of "
            + ", ".join(ON_DRIVER_DISCONNECT_CHOICES))

    brain_state_file = _as_str(data, "brain_state_file", DEFAULT_BRAIN_STATE_FILE,
                               f"{resolved}: ")
    if not os.path.isabs(brain_state_file):
        raise ConfigError(f"{resolved}: brain_state_file must be an absolute path")

    auth = data.get("auth") or {}
    if not isinstance(auth, dict):
        raise ConfigError(f"{resolved}: auth must be a mapping")
    password_hash = auth.get("password_hash")
    if password_hash is not None and (not isinstance(password_hash, str) or not password_hash):
        raise ConfigError(f"{resolved}: auth.password_hash must be a non-empty string")

    return UIConfig(
        host=_as_str(data, "host", DEFAULT_HOST, f"{resolved}: "),
        port=port,
        bridge_socket=_as_str(data, "bridge_socket", DEFAULT_BRIDGE_SOCKET, f"{resolved}: "),
        bridge_timeout_s=float(timeout),
        on_driver_disconnect=on_disconnect,
        task_file=_as_str(data, "task_file", DEFAULT_TASK_FILE, f"{resolved}: "),
        brain_state_file=brain_state_file,
        username=_checked_username(auth, resolved),
        password_hash=password_hash,
        source=str(resolved),
    )


def write_auth(path: str, *, password: str, username: Optional[str] = None) -> None:
    """Store a new password (hashed) and optionally a new username.

    Both values are validated before anything is written: a bad username or
    a password shorter than 8 characters raises ``ValueError`` and leaves the
    file alone. Only the ``auth`` section changes; other keys are kept. The
    file is replaced atomically and keeps its owner, group and mode when it
    already exists (new files get 0600). The plain password is never written.
    A server that is already running keeps the credentials it loaded at
    start, unless the change went through the config tab (which swaps the live
    config). Restart the UI after running this command. The in-process
    verified-credential cache is cleared as well.
    """
    # Local import: auth imports this module.
    from .auth import clear_auth_cache, hash_password, validate_new_password

    validate_new_password(password)
    if username is not None:
        validate_username(username)

    target = Path(path)
    with FILE_WRITE_LOCK:
        data: dict[str, Any] = _read_mapping(target) if target.exists() else {}
        auth = data.get("auth")
        if not isinstance(auth, dict):
            auth = {}
        auth["password_hash"] = hash_password(password)
        if username is not None:
            auth["username"] = username
        data["auth"] = auth
        atomic_write_yaml(target, data, new_mode=0o600)
    clear_auth_cache()


def read_mapping(path: Path) -> dict:
    """Public wrapper for the YAML mapping reader (``{}`` if the file is absent).

    Raises :class:`ConfigError` for bad YAML or a non-mapping top level.
    """
    return _read_mapping(path) if path.exists() else {}


def atomic_write_yaml(target: Path, data: dict, *, new_mode: int = 0o640) -> None:
    """Replace ``target`` with ``data`` as YAML, atomically.

    The temp file lives in the same directory, so ``os.replace`` is a rename
    and a reader sees either the old or the new file. An existing file keeps
    its mode, and its owner and group when we are root. A new file gets
    ``new_mode``. YAML comments are not kept (PyYAML does not round-trip them).
    On failure the temp file is removed and the error is raised.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if target.exists():
            st = target.stat()
            os.chmod(tmp, st.st_mode & 0o7777)
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except PermissionError:
                pass  # not root: the new file keeps our owner
        else:
            os.chmod(tmp, new_mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
