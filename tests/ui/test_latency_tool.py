"""tools/latency/measure_latency.py against the real Pi UI app and a fake bridge (issue #202).

The UI runs under uvicorn on a random 127.0.0.1 port, in a thread. The bridge
is a fake Unix socket server that answers each command from a table and
records every request. Nothing moves, nothing touches a serial port.
"""

import json
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from ui.app import create_app
from ui.auth import hash_password
from ui.config import UIConfig

_TOOL_DIR = Path(__file__).resolve().parents[2] / "tools" / "latency"
if str(_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOL_DIR))

import measure_latency as ml  # noqa: E402

PASSWORD = "latency-test-pw"
STATE_REPLY = {"control": {"drive": "human", "camera": "human"}, "maintenance": False,
               "link_up": True, "battery": 7.4}


# -- stats math -----------------------------------------------------------------

def test_summarize_known_samples():
    s = ml.summarize([float(x) for x in range(1, 11)])  # 1..10
    assert s == {"min": 1.0, "median": 5.5, "p95": 10.0, "max": 10.0, "mean": 5.5}


def test_summarize_p95_is_nearest_rank():
    assert ml.summarize([float(x) for x in range(1, 21)])["p95"] == 19.0  # ceil(0.95*20)=19
    assert ml.summarize([float(x) for x in range(1, 22)])["p95"] == 20.0  # ceil(0.95*21)=20
    assert ml.summarize([float(x) for x in range(1, 101)])["p95"] == 95.0


def test_summarize_odd_unsorted_and_single():
    assert ml.summarize([9.0, 1.0, 5.0])["median"] == 5.0
    single = ml.summarize([4.25])
    assert single["min"] == single["median"] == single["p95"] == single["max"] == 4.25


def test_summarize_empty_raises():
    with pytest.raises(ValueError):
        ml.summarize([])


def test_ws_url_maps_schemes_and_rejects_others():
    assert ml.ws_url("http://pi.local:8090", "/ws/ping") == "ws://pi.local:8090/ws/ping"
    assert ml.ws_url("https://pi.local", "/ws/control") == "wss://pi.local/ws/control"
    for bad in ("ftp://pi", "pi.local:8090", "http://"):
        with pytest.raises(ValueError):
            ml.ws_url(bad, "/")


# -- fakes ------------------------------------------------------------------------

class FakeBridge:
    """Unix-socket bridge stand-in: one JSON line in, one JSON line out, per connection."""

    def __init__(self, replies):
        self.replies = replies  # cmd name -> reply dict
        self.requests = []
        self._dir = tempfile.mkdtemp(prefix="tlat", dir=os.environ.get("TMPDIR", "/tmp"))  # short path
        self.path = os.path.join(self._dir, "bridge.sock")
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline(65536).decode())
                outer.requests.append(req)
                reply = outer.replies.get(req.get("cmd"), {"ok": False, "error": "unknown"})
                self.wfile.write((json.dumps(reply) + "\n").encode())

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self._server = Server(self.path, Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def commands(self):
        return [r.get("cmd") for r in self.requests]

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        shutil.rmtree(self._dir, ignore_errors=True)


@pytest.fixture
def bridge():
    fake = FakeBridge({"state": STATE_REPLY, "drive": {"ok": True, "seq": 1}})
    yield fake
    fake.close()


@pytest.fixture
def ui_server(bridge, tmp_path):
    cfg = UIConfig(bridge_socket=bridge.path, bridge_timeout_s=1.0,
                   task_file=str(tmp_path / "task.json"),
                   password_hash=hash_password(PASSWORD))
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=0,
                                           log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def password_env(monkeypatch):
    monkeypatch.setenv("TANKIE_UI_PASSWORD", PASSWORD)
    return PASSWORD


def _closed_port_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"  # nothing listens here any more


def _run(argv, capsys):
    rc = ml.main(argv)
    out = capsys.readouterr().out
    return rc, out


# -- end to end ----------------------------------------------------------------------

def test_full_run_json_has_documented_fields(ui_server, bridge, password_env, capsys):
    rc, out = _run(["--url", ui_server, "--socket", bridge.path, "-n", "3",
                    "--scenario", "idle", "--services", "", "--json"], capsys)
    assert rc == 0, out
    rec = json.loads(out)
    assert rec["schema"] == ml.SCHEMA_VERSION
    assert rec["scenario"] == "idle"
    assert rec["timestamp"].endswith("+00:00")
    assert set(rec["host"]) == {"hostname", "cpu_count", "loadavg", "services"}
    assert rec["host"]["services"] == {}
    assert set(rec["params"]) == {"url", "user", "socket", "count", "timeout_s", "esp"}
    assert list(rec["measurements"]) == list(ml.MEASUREMENT_ORDER)
    for key in ("ui_ping", "ui_control", "bridge_state"):
        m = rec["measurements"][key]
        assert m["status"] == "ok" and m["error"] is None
        assert m["n"] == 3
        for field in ("min", "median", "p95", "max", "mean"):
            assert isinstance(m[field], float) and m[field] >= 0
        assert m["min"] <= m["median"] <= m["p95"] <= m["max"]
    esp = rec["measurements"]["bridge_esp_ack"]
    assert esp["status"] == "skipped" and "--esp" in esp["reason"] and esp["n"] == 0


def test_bridge_side_only_state_is_sent_without_esp_flag(ui_server, bridge, password_env, capsys):
    rc, _ = _run(["--url", ui_server, "--socket", bridge.path, "-n", "2", "--services", ""], capsys)
    assert rc == 0
    assert bridge.commands(), "expected bridge traffic"
    assert set(bridge.commands()) == {"state"}, "only state may reach the bridge without --esp"
    assert all(r.get("src") in ("cli", "ui") for r in bridge.requests)


def test_esp_ack_sends_only_a_zero_drive_when_preconditions_hold(ui_server, bridge, password_env, capsys):
    bridge.replies["state"] = dict(STATE_REPLY, maintenance=True)
    rc, out = _run(["--url", ui_server, "--socket", bridge.path, "-n", "4", "--esp",
                    "--services", "", "--json"], capsys)
    assert rc == 0, out
    esp = json.loads(out)["measurements"]["bridge_esp_ack"]
    assert esp["status"] == "ok" and esp["n"] == 4
    drives = [r for r in bridge.requests if r.get("cmd") == "drive"]
    assert drives == [{"cmd": "drive", "speed": 0, "steer": 0, "src": "cli"}] * 4
    assert set(bridge.commands()) <= {"state", "drive"}, "no stop, mode or camera command"


def test_esp_ack_skipped_without_maintenance_writes_nothing(ui_server, bridge, password_env, capsys):
    rc, out = _run(["--url", ui_server, "--socket", bridge.path, "-n", "2", "--esp",
                    "--services", "", "--json"], capsys)
    assert rc == 0, out
    esp = json.loads(out)["measurements"]["bridge_esp_ack"]
    assert esp["status"] == "skipped" and "maintenance" in esp["reason"]
    assert "drive" not in bridge.commands()


def test_esp_ack_skipped_in_ai_drive_mode(ui_server, bridge, password_env, capsys):
    bridge.replies["state"] = {"control": {"drive": "ai", "camera": "human"}, "maintenance": True}
    rc, out = _run(["--url", ui_server, "--socket", bridge.path, "-n", "2", "--esp",
                    "--services", "", "--json"], capsys)
    esp = json.loads(out)["measurements"]["bridge_esp_ack"]
    assert esp["status"] == "skipped" and "ai mode" in esp["reason"]
    assert "drive" not in bridge.commands()


def test_missing_bridge_is_reported_and_other_measurements_run(ui_server, password_env, capsys, tmp_path):
    rc, out = _run(["--url", ui_server, "--socket", str(tmp_path / "nope.sock"), "-n", "2",
                    "--services", "", "--json"], capsys)
    rec = json.loads(out)
    assert rc == 1  # a failed measurement makes the run fail, after all of them ran
    m = rec["measurements"]
    assert m["bridge_state"]["status"] == "error" and m["bridge_state"]["n"] == 0
    assert m["bridge_state"]["median"] is None
    assert m["ui_ping"]["status"] == "ok"
    assert m["ui_control"]["status"] == "ok"


def test_ui_down_is_reported_and_bridge_still_measured(bridge, password_env, capsys):
    rc, out = _run(["--url", _closed_port_url(), "--socket", bridge.path, "-n", "2",
                    "--services", "", "--json", "--timeout", "1"], capsys)
    rec = json.loads(out)
    assert rc == 1
    assert rec["measurements"]["ui_ping"]["status"] == "error"
    assert rec["measurements"]["ui_control"]["status"] == "error"
    assert rec["measurements"]["ui_ping"]["n"] == 0
    assert rec["measurements"]["bridge_state"]["status"] == "ok"


def test_wrong_password_is_401_error_not_a_crash(ui_server, bridge, monkeypatch, capsys):
    monkeypatch.setenv("TANKIE_UI_PASSWORD", "not-the-password")
    rc, out = _run(["--url", ui_server, "--socket", bridge.path, "-n", "2",
                    "--services", "", "--json"], capsys)
    rec = json.loads(out)
    assert rc == 1
    assert rec["measurements"]["ui_ping"]["status"] == "error"
    assert "wrong username or password" in rec["measurements"]["ui_ping"]["error"]
    assert PASSWORD not in out and "not-the-password" not in out  # secrets never printed
    assert rec["measurements"]["bridge_state"]["status"] == "ok"


def test_password_is_required_without_env_or_tty(bridge, monkeypatch, capsys):
    monkeypatch.delenv("TANKIE_UI_PASSWORD", raising=False)
    rc = ml.main(["--socket", bridge.path, "-n", "1", "--services", ""])  # pytest stdin is not a TTY
    assert rc == 2
    assert "TANKIE_UI_PASSWORD" in capsys.readouterr().err


def test_out_appends_one_json_line_per_run(ui_server, bridge, password_env, tmp_path, capsys):
    out_file = tmp_path / "runs" / "latency.jsonl"
    for scenario in ("idle", "brain-running"):
        rc, _ = _run(["--url", ui_server, "--socket", bridge.path, "-n", "2", "--services", "",
                      "--scenario", scenario, "--out", str(out_file)], capsys)
        assert rc == 0
    lines = out_file.read_text().splitlines()
    assert [json.loads(line)["scenario"] for line in lines] == ["idle", "brain-running"]


def test_bad_scenario_label_is_refused(bridge, password_env):
    with pytest.raises(SystemExit):
        ml.build_parser().parse_args(["--scenario", "../etc"])


def test_text_table_shows_every_measurement(ui_server, bridge, password_env, capsys):
    rc, out = _run(["--url", ui_server, "--socket", bridge.path, "-n", "2", "--services", "",
                    "--scenario", "idle"], capsys)
    assert rc == 0
    for label in ("/ws/ping", "/ws/control", "state (cli)", "ESP ack"):
        assert label in out
    assert "Scenario: idle" in out
