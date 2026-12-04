"""Async one-shot client for the serial bridge socket (issue #197).

Same wire contract as the brain's client (``raspberry_pi/brain/bridge_client.py``):
connect to the Unix socket, send one JSON line, read one JSON line, close.
Unlike the brain client this one raises, because the UI turns the failure
into an HTTP status. :class:`BridgeUnavailable` covers every failure: no
socket, refused connection, timeout, closed without a reply, an oversized or
non-JSON reply.

The UI is never a drive writer. Only ``state`` is used here.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Mapping

__all__ = ["BridgeUnavailable", "send_command", "MAX_REPLY_BYTES"]

# The bridge's state dict is small. This caps how much a misbehaving peer can
# make us buffer. asyncio's default StreamReader limit is 64 KiB.
MAX_REPLY_BYTES = 64 * 1024


class BridgeUnavailable(Exception):
    """The bridge could not answer. ``str(exc)`` is safe to show to a client.

    ``timed_out`` is True when the socket exchange ran past ``timeout_s``.
    """

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out


async def send_command(
    socket_path: str,
    cmd: Mapping[str, Any],
    timeout_s: float,
) -> Dict[str, Any]:
    """Send ``cmd`` to the bridge and return its JSON-object reply.

    The whole exchange (connect, write, read) is bounded by ``timeout_s``.
    Raises :class:`BridgeUnavailable` on any failure.
    """
    try:
        line = json.dumps(cmd, separators=(",", ":")) + "\n"
    except (TypeError, ValueError) as exc:
        raise BridgeUnavailable(f"unserialisable command: {type(exc).__name__}") from exc

    try:
        return await asyncio.wait_for(_exchange(socket_path, line), timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        raise BridgeUnavailable(f"bridge timeout after {timeout_s}s", timed_out=True) from exc
    except OSError as exc:
        raise BridgeUnavailable(f"bridge unreachable: {type(exc).__name__}") from exc


async def _exchange(socket_path: str, line: str) -> Dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(socket_path, limit=MAX_REPLY_BYTES)
    try:
        writer.write(line.encode("utf-8"))
        await writer.drain()
        try:
            raw = await reader.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                raise BridgeUnavailable("bridge closed without a response") from exc
            raise BridgeUnavailable("bridge closed mid-response") from exc
        except asyncio.LimitOverrunError as exc:
            raise BridgeUnavailable("bridge response too large") from exc
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeUnavailable("malformed bridge response") from exc
    if not isinstance(parsed, dict):
        raise BridgeUnavailable("bridge response was not a JSON object")
    return parsed
