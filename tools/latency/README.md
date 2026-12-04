← [Tankie](../../README.md) · [Docs index](../../docs/README.md) · *Latency tool*

# Control-path latency (issue #202)

`measure_latency.py` measures the **software** part of the human control path
on the Pi, so you can compare runs in different scenarios (idle; brain running;
brain, mediamtx and the VLM client running; streaming video). It is a good-to-know
tool, not a gate.

It measures these legs, in ms (min, median, p95, max):

| Measurement | What it does | Side effects |
|---|---|---|
| `ui_ping` | N × WebSocket connect to `/ws/ping` (Basic auth) until `pong`. Includes the handshake, as a page load does. One warm-up is not counted. | none |
| `ui_control` | N × one `{"type":"drive","speed":0,"steer":0}` on one open `/ws/control`, until the reply. The UI refuses it at once (`not_driver`), because a watcher's drive never reaches the bridge. | none |
| `bridge_state` | N × `{"cmd":"state","src":"cli"}` over `/run/tankie/bridge.sock`. Socket plus bridge overhead. | none (`state` never touches the ESP) |
| `bridge_esp_ack` | **opt-in, `--esp`:** N × `{"cmd":"drive","speed":0,"steer":0,"src":"cli"}`, the time to the ESP's ack. | **Writes a zero drive to the ESP** (see below) |

**It never moves the tank.** It sends no `pan`, `tilt`, `center`, `sweep`,
non-zero drive, `control` or `maintenance` command, and no `stop`.

### Why this command for `bridge_esp_ack`

The ESP acks `drive`, `pan`, `tilt`, `pan-rel`, `tilt-rel`, `center`, `sweep`
and `stop`. Of these, only `drive 0 0` and `stop` are harmless, and both have
side effects:

- `stop` in **ai** drive mode is the kill switch: it switches drive to human.
  Not acceptable.
- `drive 0 0` from `cli` is never a kill switch. It needs drive in **human**
  mode and maintenance on, and otherwise it is refused and never reaches the ESP.
  It sends a zero to the ESP, which is a stop, and it clears the bridge's
  active drive. If someone is holding the stick, the browser's keep-alive resumes
  driving within about 200 ms.
- `get_wifi` and `hello` are not acked (`hello` is not a socket command at all),
  so they cannot measure an ack.

So `bridge_esp_ack` uses `drive 0 0` from `src: cli`, and runs only when the
script's pre-check (`state`) shows `control.drive == "human"` and
`maintenance == true`. Otherwise it is **skipped and nothing is written**. Turn
maintenance on in the Control tab first. Don't run it while someone is driving.

## Running it on the Pi

The UI venv already has `websockets`. Run with its Python:

```sh
UI_PY=/usr/local/lib/tankie/ui-venv/bin/python
read -rsp "UI password: " TANKIE_UI_PASSWORD; export TANKIE_UI_PASSWORD; echo
$UI_PY tools/latency/measure_latency.py --scenario idle -n 100
```

`TANKIE_UI_PASSWORD` is read from the environment or prompted for on a
terminal. The password is never a command-line argument, so it does not appear
in `ps`. Outside the UI venv, `pip install websockets` first. Without it, the
`ui_*` measurements report an error and the rest still run.

Options: `--url` (default `http://localhost:8090`), `--user` (default `Tankie`),
`--socket` (default `/run/tankie/bridge.sock`), `-n` (samples, default 50),
`--scenario` (label: letters, digits, `.`, `_`, `-`), `--timeout` (seconds per
reply), `--esp` (see above), `--services` (systemd units to report, default
`tankie-brain,mediamtx`; empty to skip), `--json`, `--out FILE`.

Exit status: `0` if every measurement is ok or skipped, `1` if any failed, `2`
for bad usage (no password, bad URL). A failed component is reported and the
other measurements still run.

### The scenarios

Use the same `-n` and the same network each time.

```sh
# 1. Idle: stop the brain and mediamtx, then measure.
sudo systemctl stop tankie-brain mediamtx
$UI_PY tools/latency/measure_latency.py --scenario idle -n 200 --out ~/latency/runs.jsonl

# 2. Brain running: start the brain, wait ~1 min for it to settle, then measure.
sudo systemctl start tankie-brain
$UI_PY tools/latency/measure_latency.py --scenario brain -n 200 --out ~/latency/runs.jsonl

# 3. Streaming video: open the stream from a browser (mediamtx running), then measure.
sudo systemctl start mediamtx
$UI_PY tools/latency/measure_latency.py --scenario brain-stream -n 200 --out ~/latency/runs.jsonl
```

For a "VLM client" scenario, start the VLM client on top of the brain scenario,
then run the same command with a matching `--scenario` label. Change one thing
at a time between runs, or the comparison won't mean much.

`--esp` (for `bridge_esp_ack`) is the only option that writes to the ESP. Add
it only when maintenance is on and no one is driving.

Keep the `--out` file. Each run is one JSON line, so you can compare runs with
`jq`, a spreadsheet or a short script:

```sh
jq -r '[.scenario, .timestamp, .measurements.ui_ping.median, .measurements.ui_ping.p95,
        .measurements.bridge_state.median, .host.loadavg[0]] | @tsv' ~/latency/runs.jsonl
```

## Output format

The table is for reading. `--json` prints the run as one object. `--out` appends
the same object as one line. Fields:

```
schema            1 (bump when a field changes meaning)
scenario          the --scenario label
timestamp         UTC, ISO 8601, when the run started
host              hostname, cpu_count, loadavg (1, 5, 15 min; null if unavailable),
                  services: {unit: "active" | "inactive" | "failed" | "unknown"}
params            url, user (no password), socket, count, timeout_s, esp
measurements      one object per leg: ui_ping, ui_control, bridge_state, bridge_esp_ack
  label           human name of the leg
  status          "ok" | "error" | "skipped"
  n               samples taken (may be fewer than count on error)
  min, median, p95, max, mean   ms, null when n is 0
  error           text when status is "error"
  reason          text when status is "skipped"
```

Statistics: `median` is the usual median. `p95` is nearest-rank (the smallest
sample with at least 95 % of samples at or below it). For `n` ≤ 20 it equals the
max, so use at least 50 samples for a useful p95.

## What the numbers mean (and don't)

- They measure the **software path** only: the Python/WebSocket/HTTP stack in
  the UI, the bridge's Unix socket and dispatch, and the bridge→ESP serial round
  trip including the ESP's ack handling. The ESP is acking, not moving.
- `ui_ping` includes a new WebSocket handshake each time. The first request
  pays for one password check (scrypt, tens of ms on a Pi Zero 2 W); the UI
  caches successful checks after that, so the warm-up is not counted.
- `ui_control` reuses one connection. It is the closest thing to the browser's
  stick message. The stick's own rate is not measured.
- `bridge_state` and `bridge_esp_ack` each open a new Unix socket connection,
  as the UI and brain do.
- A high `loadavg` or a busy brain will raise the tail (p95/max), not the
  median. Compare runs at a similar load and note `loadavg` in the table.
- **Not measured:** camera capture and encode, the network between the browser
  and the Pi (Wi-Fi), the browser's input and render, the ESP's motor response,
  and the physical motion. **End-to-end motor latency needs an external
  measurement** (for example a high-speed camera or a light sensor on the wheels,
  with a trigger from the browser). This tool cannot give it.

## Tests

`tests/ui/test_latency_tool.py` (the `ui-tests` CI job) runs the tool against the
real UI app under uvicorn and a fake bridge socket. It checks the stats math,
the JSON fields, that only `state` reaches the bridge without `--esp`, that the
`--esp` zero drive is sent only when the preconditions hold, that a missing
bridge or UI is reported without stopping the run, and that the password is not
printed. Run it with `bash tests/run_ui_tests.sh`.
