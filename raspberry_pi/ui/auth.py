"""HTTP Basic auth for the Pi UI (issue #197, decision D19).

* Passwords are hashed with ``hashlib.scrypt`` (stdlib only) and a random
  salt. Stored form: ``scrypt$<n>$<r>$<p>$<salt hex>$<hash hex>``.
* Comparisons use ``hmac.compare_digest`` (constant time).
* scrypt is slow (tens of ms, several times that on a Pi Zero 2 W), so the
  middleware caches *successful* verifications: a bounded set of keyed HMACs
  of the ``Authorization`` header (see :func:`clear_auth_cache`). Failures are
  never cached. A miss runs scrypt in a worker thread, one at a time, so the
  event loop keeps serving.
* :class:`BasicAuthMiddleware` takes the config or a getter for it. The app
  passes a getter, so new credentials apply at once (see ``app.py``).
* :class:`BasicAuthMiddleware` is a pure ASGI middleware, so it covers every
  HTTP route, the static files and every WebSocket, including routes added
  later. A FastAPI route dependency would miss the static mount.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import hashlib
import hmac
import json
import logging
import secrets
from typing import Callable, Optional, Tuple

from .config import DEFAULT_PASSWORD, UIConfig

__all__ = [
    "hash_password",
    "verify_password",
    "check_credentials",
    "validate_new_password",
    "clear_auth_cache",
    "BasicAuthMiddleware",
]

log = logging.getLogger("ui.auth")

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024  # 128 * n * r = 16 MiB at the defaults
_SALT_BYTES = 16
_MIN_PASSWORD_LEN = 8
_MAX_PASSWORD_LEN = 256
_MAX_AUTH_HEADER = 1024
# Successful verifications kept in memory (oldest evicted first).
_AUTH_CACHE_MAX = 16
# Pause after a failed password check. It slows brute force; asyncio.sleep,
# so it never blocks the loop.
_FAILURE_DELAY_S = 0.2

_REALM_HEADER = b'Basic realm="Tankie"'


def validate_new_password(password: str) -> None:
    """Raise ``ValueError`` if ``password`` is unsuitable as a new password."""
    if len(password) < _MIN_PASSWORD_LEN:
        raise ValueError(f"password must be at least {_MIN_PASSWORD_LEN} characters")
    if len(password) > _MAX_PASSWORD_LEN:
        raise ValueError(f"password must be at most {_MAX_PASSWORD_LEN} characters")


def hash_password(password: str) -> str:
    """Hash ``password`` with a fresh random salt. Returns the stored form."""
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """True if ``password`` matches the ``stored`` hash.

    A malformed ``stored`` value returns False (fail closed); it never raises.
    """
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        log.error("auth.password_hash in the UI config is malformed; login is disabled")
        return False
    return hmac.compare_digest(candidate, expected)


def check_credentials(config: UIConfig, username: str, password: str) -> bool:
    """Check a Basic-auth username/password against ``config``.

    Both comparisons always run, so the result does not reveal which one
    failed. With no stored hash, the default password applies.
    """
    user_ok = hmac.compare_digest(username.encode("utf-8"), config.username.encode("utf-8"))
    if config.password_hash is None:
        pass_ok = hmac.compare_digest(password.encode("utf-8"), DEFAULT_PASSWORD.encode("utf-8"))
    else:
        pass_ok = verify_password(password, config.password_hash)
    return user_ok and pass_ok


def _parse_basic(value: Optional[bytes]) -> Optional[Tuple[str, str]]:
    """Parse an ``Authorization: Basic ...`` header value. None if unusable."""
    if not value or len(value) > _MAX_AUTH_HEADER:
        return None
    try:
        scheme, _, token = value.decode("latin-1").partition(" ")
        if scheme.lower() != "basic" or not token:
            return None
        decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    username, sep, password = decoded.partition(":")
    if not sep:
        return None
    return username, password


def _header(scope: dict, name: bytes) -> Optional[bytes]:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value
    return None


# --- verified-credential cache ----------------------------------------------
# Keys are HMAC-SHA256(process key, config fingerprint || Authorization value),
# so the raw header (and the password in it) is never kept in memory, and a
# different config never matches an old entry. The process key is random per
# start, so the tags mean nothing outside this process.
_CACHE_KEY = secrets.token_bytes(32)
_verified: "collections.OrderedDict[bytes, None]" = collections.OrderedDict()


def clear_auth_cache() -> None:
    """Forget every cached verification. Call after the credentials change."""
    _verified.clear()


def _config_fingerprint(config: UIConfig) -> bytes:
    stored = config.password_hash if config.password_hash is not None else "<default>"
    return hashlib.sha256(f"{config.username}\0{stored}".encode("utf-8")).digest()


def _cache_tag(config: UIConfig, header_value: bytes) -> bytes:
    return hmac.new(_CACHE_KEY, _config_fingerprint(config) + header_value, hashlib.sha256).digest()


def _remember(tag: bytes) -> None:
    _verified[tag] = None
    _verified.move_to_end(tag)
    while len(_verified) > _AUTH_CACHE_MAX:
        _verified.popitem(last=False)


class BasicAuthMiddleware:
    """Reject any HTTP or WebSocket request without valid Basic credentials."""

    def __init__(self, app, config: "UIConfig | Callable[[], UIConfig]") -> None:
        self.app = app
        # A callable lets the app swap in new credentials at run time (the
        # config tab, #199) without rebuilding the middleware stack.
        self._get_config: Callable[[], UIConfig] = config if callable(config) else (lambda: config)
        # One scrypt at a time: bounds memory (~16 MiB per run) on the Pi.
        self._scrypt_slot = asyncio.Semaphore(1)

    async def _authorized(self, header_value: Optional[bytes]) -> bool:
        if header_value is None:
            return False
        creds = _parse_basic(header_value)
        if creds is None:
            return False

        config = self._get_config()
        tag = _cache_tag(config, header_value)
        if tag in _verified:
            _verified.move_to_end(tag)
            return True

        async with self._scrypt_slot:
            ok = await asyncio.to_thread(check_credentials, config, *creds)
        if ok:
            _remember(tag)
        else:
            await asyncio.sleep(_FAILURE_DELAY_S)
        return ok

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            # lifespan and anything else pass through untouched.
            await self.app(scope, receive, send)
            return

        if await self._authorized(_header(scope, b"authorization")):
            await self.app(scope, receive, send)
            return

        client = (scope.get("client") or ("-", 0))[0]
        log.warning("auth rejected: %s %s from %s", scope["type"], scope.get("path", ""), client)

        if scope["type"] == "websocket":
            # Consume the connect event, then refuse before accepting. The
            # client sees the handshake fail (close code 1008).
            await receive()
            await send({"type": "websocket.close", "code": 1008})
            return

        body = json.dumps({"ok": False, "error": "unauthorized"}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", _REALM_HEADER),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body})
