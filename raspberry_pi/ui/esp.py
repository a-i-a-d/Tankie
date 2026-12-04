"""Validation for the ESP card of the config tab (issue #199, part 2).

The UI checks the same limits the firmware enforces (``tankie/serialproto.cpp``,
``tankie/wificfg.h``), so a typo is refused before it reaches the ESP. The
bridge and the firmware check again.

Error messages name the field and the rule, never the value: a Wi-Fi password
or an OTA password must not come back in a response or a log line.

Stdlib only.
"""

from __future__ import annotations

import ipaddress
from typing import Any, Dict, Mapping

__all__ = ["EspInputError", "validate_wifi", "validate_ota_auth"]

# 802.11 caps the SSID at 32 bytes (the firmware accepts 64, we keep the standard).
SSID_MAX_BYTES = 32
# WPA2 passphrases are 8..63 bytes. An empty password means an open network.
PASS_MIN_BYTES = 8
PASS_MAX_BYTES = 63
# OTA login (issue #201; wificfg.h OTA_MAX_USER / OTA_MIN_PASS / OTA_MAX_PASS).
OTA_USER_MAX = 32
OTA_PASS_MIN = 4
OTA_PASS_MAX = 64


class EspInputError(ValueError):
    """Input refused before anything is sent. ``errors`` maps field -> message."""

    def __init__(self, errors: Dict[str, str]) -> None:
        super().__init__("invalid settings")
        self.errors = errors


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _printable_ascii(text: str) -> bool:
    return all(0x20 <= ord(ch) <= 0x7E for ch in text)


def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def validate_wifi(body: Mapping[str, Any]) -> Dict[str, Any]:
    """Check a Wi-Fi save or reset. Returns the fields for ``set_wifi``.

    ``{"reset": true}`` clears the Wi-Fi config. Otherwise ``ssid`` (1..32
    UTF-8 bytes) and ``pass`` (empty or 8..63 bytes) are required. ``ip`` is
    empty or "dhcp" (DHCP), or a static IPv4 address that needs a ``gateway``.
    Control characters are refused in every text field.
    """
    errors: Dict[str, str] = {}

    if "reset" in body:
        if body["reset"] is not True:
            raise EspInputError({"reset": "must be true to reset the Wi-Fi config"})
        return {"reset": True}

    ssid = body.get("ssid")
    if not isinstance(ssid, str) or ssid == "":
        errors["ssid"] = "required"
    else:
        if _has_control(ssid):
            errors["ssid"] = "must not contain control characters"
        elif len(ssid.encode("utf-8")) > SSID_MAX_BYTES:
            errors["ssid"] = "must be at most %d bytes (UTF-8)" % SSID_MAX_BYTES

    password = body.get("pass")
    if not isinstance(password, str):
        errors["pass"] = "required (empty for an open network)"
    else:
        size = len(password.encode("utf-8"))
        if _has_control(password):
            errors["pass"] = "must not contain control characters"
        elif size != 0 and not (PASS_MIN_BYTES <= size <= PASS_MAX_BYTES):
            errors["pass"] = "must be empty or %d-%d bytes" % (PASS_MIN_BYTES, PASS_MAX_BYTES)

    ip = body.get("ip", "")
    gateway = body.get("gateway", "")
    if not isinstance(ip, str):
        errors["ip"] = "must be text"
    if not isinstance(gateway, str):
        errors["gateway"] = "must be text"
    if "ip" not in errors and ip not in ("", "dhcp") and not _is_ipv4(ip):
        errors["ip"] = "must be dhcp, empty, or an IPv4 address"
    if "gateway" not in errors:
        static_ip = "ip" not in errors and ip not in ("", "dhcp")
        if gateway != "" and not _is_ipv4(gateway):
            errors["gateway"] = "must be an IPv4 address or empty"
        elif static_ip and gateway == "":
            errors["gateway"] = "required with a static IP"
        elif not static_ip and gateway != "":
            errors["gateway"] = "only with a static IP"

    if errors:
        raise EspInputError(errors)

    out: Dict[str, Any] = {"ssid": ssid, "pass": password}
    if ip not in ("", "dhcp"):
        out["ip"] = ip
        out["gateway"] = gateway
    return out


def validate_ota_auth(body: Mapping[str, Any]) -> Dict[str, str]:
    """Check an OTA login change. Returns ``{"user", "password"}`` for ``set_ota_auth``.

    The user is 1..32 printable ASCII without ':' (HTTP Basic). The password is
    4..64 printable ASCII. Anything else is refused: the ESP stores bytes as
    they arrive, so non-ASCII would be stored mangled.
    """
    errors: Dict[str, str] = {}
    user = body.get("user")
    password = body.get("password")

    if not isinstance(user, str) or user == "":
        errors["user"] = "required"
    elif not _printable_ascii(user):
        errors["user"] = "must be printable ASCII (no umlauts or control characters)"
    elif len(user) > OTA_USER_MAX:
        errors["user"] = "must be at most %d characters" % OTA_USER_MAX
    elif ":" in user:
        errors["user"] = "must not contain ':'"

    if not isinstance(password, str) or password == "":
        errors["password"] = "required"
    elif not _printable_ascii(password):
        errors["password"] = "must be printable ASCII (no umlauts or control characters)"
    elif not (OTA_PASS_MIN <= len(password) <= OTA_PASS_MAX):
        errors["password"] = "must be %d-%d characters" % (OTA_PASS_MIN, OTA_PASS_MAX)

    if errors:
        raise EspInputError(errors)
    return {"user": user, "password": password}
