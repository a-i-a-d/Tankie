"""Entry point for the Pi UI (issue #197).

    python3 -m ui                   serve (the default; used by tankie-ui.service)
    python3 -m ui set-password      change the login password (hashed into the config)

Run from ``raspberry_pi/`` in a checkout, or from ``/usr/local/lib/tankie``
on the Pi. The config path comes from ``--config``, then ``TANKIE_UI_CONFIG``,
then ``/etc/tankie/ui.yaml``.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
from typing import Optional, Sequence

from . import __version__
from .config import ConfigError, load_config, resolve_config_path, write_auth

LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR"]


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m ui",
        description="Tankie Pi UI: FastAPI control and config page behind HTTP Basic auth.",
    )
    p.add_argument("--config", help="path to ui.yaml (default: $TANKIE_UI_CONFIG or /etc/tankie/ui.yaml)")
    p.add_argument("--log-level", default="INFO", choices=LOG_LEVELS, help="logging level (default: INFO)")
    p.add_argument("--version", action="version", version=f"ui {__version__}")
    sub = p.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the web server (default)")
    sp = sub.add_parser("set-password", help="set the login password (stored hashed)")
    sp.add_argument("--username", help="also change the login username")
    sp.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the new password from stdin (one line) instead of prompting",
    )
    return p


def _read_new_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("New password: ")
    second = getpass.getpass("Repeat new password: ")
    if first != second:
        raise ValueError("passwords do not match")
    return first


def _set_password(args: argparse.Namespace) -> int:
    path = resolve_config_path(args.config)
    password = _read_new_password(args.password_stdin)
    write_auth(path, password=password, username=args.username)  # validates both
    print(f"password updated in {path}; restart the UI to apply "
          "(sudo systemctl restart tankie-ui), or change it in the Config tab, which applies at once")
    return 0


def _serve(args: argparse.Namespace) -> int:
    import uvicorn  # imported here so `set-password` works without the server stack

    from .app import create_app
    from .settings import SettingsPaths

    cfg = load_config(args.config)
    log = logging.getLogger("ui.__main__")
    if cfg.uses_default_password:
        log.warning("UI is using the default login (Tankie/Tankie); "
                    "change it with: python3 -m ui set-password")
    log.info("ui starting on %s:%s (bridge=%s, config=%s)",
             cfg.host, cfg.port, cfg.bridge_socket, cfg.source)
    # The config tab (#199) saves the UI file it was started from.
    paths = SettingsPaths(ui=resolve_config_path(args.config))
    uvicorn.run(create_app(cfg, settings_paths=paths), host=cfg.host, port=cfg.port,
                log_level=args.log_level.lower())
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        if args.command == "set-password":
            return _set_password(args)
        return _serve(args)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
