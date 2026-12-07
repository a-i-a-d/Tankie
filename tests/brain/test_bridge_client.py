"""Tests for brain.bridge_client (issue #80 Phase 2 T4, #161).

The client is a one-shot Unix-socket request/response. These tests stand up a
real Unix-socket server in a temp dir and drive the REAL ``BridgeClient.send``:

  * a response over ``MAX_RESPONSE_BYTES`` is rejected (``bridge response too
    large``) instead of buffering unboundedly (issue #161);
  * a normal JSON-line response is parsed and returned (no regression).

The client's contract is "never raises": a missing socket, a timeout and a
malformed response all become ``{"ok": False, "error": ...}`` data.
"""

from __future__ import annotations

import socket
import threading

from brain.bridge_client import BridgeClient


def _serve_once(sock_path: str, reply: bytes, timeout_s: float = 5.0) -> threading.Thread:
    """Bind a Unix socket at ``sock_path``; on the single connection read the
    client's command line and send ``reply`` (raw bytes, no newline added)."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(1)
    server.settimeout(timeout_s)

    def serve():
        try:
            conn, _ = server.accept()
        except OSError:
            return
        try:
            conn.recv(4096)  # the client's command line
            conn.sendall(reply)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return t


def test_bridge_client_caps_oversized_response(tmp_path):
    """Issue #161: a bridge response over MAX_RESPONSE_BYTES is rejected
    instead of buffering unboundedly in the reflex loop."""
    sock_path = str(tmp_path / "bridge.sock")
    oversized = b"A" * 9000  # > BridgeClient.MAX_RESPONSE_BYTES (8192), no newline
    t = _serve_once(sock_path, oversized)
    try:
        client = BridgeClient(sock_path, timeout_s=5.0)
        result = client.send({"cmd": "state"})
    finally:
        t.join(5.0)
    assert result == {"ok": False, "error": "bridge response too large"}, result


def test_bridge_client_normal_response(tmp_path):
    """A normal JSON-line response is parsed and returned (no regression)."""
    sock_path = str(tmp_path / "bridge.sock")
    t = _serve_once(sock_path, b'{"ok": true, "note": "hi"}\n')
    try:
        client = BridgeClient(sock_path, timeout_s=5.0)
        result = client.send({"cmd": "state"})
    finally:
        t.join(5.0)
    assert result == {"ok": True, "note": "hi"}, result


def test_bridge_client_missing_socket_is_data(tmp_path):
    """A missing socket is data (``bridge unreachable``), never an exception."""
    sock_path = str(tmp_path / "does-not-exist.sock")
    client = BridgeClient(sock_path, timeout_s=1.0)
    result = client.send({"cmd": "state"})
    assert result["ok"] is False
    assert "bridge unreachable" in result["error"]
