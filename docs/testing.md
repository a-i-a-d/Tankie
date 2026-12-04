← [Tankie](../README.md) · [Docs index](README.md) · *Testing*

# Testing

The ESP8266 firmware logic is covered by a host-side unit-test suite (no ESP
toolchain needed) in [tests/](../tests/), plus a CI compile-check for the full
sketch in [.github/workflows/tests.yml](../.github/workflows/tests.yml).

## Host-side unit tests (firmware)

- `tests/test_wheels.cpp` — the pure drive-math `computeWheels()`
  ([tankie/wheels.cpp](../tankie/wheels.cpp), no Arduino deps): straight /
  turn-left / turn-right in fwd + rev, spin-in-place at `speed == 0`, the
  clamped ±255 extreme corners (issue #14), and an exhaustive
  (speed, steer) matrix check that both outputs stay within [-255, 255].
- `tests/test_tankdrive.cpp` — `TankDrive` end-to-end through the real
  `Motor` H-bridge: the full branch matrix (stop / spin-in-place / fw / bw
  x straight / left / right, partial steer, boundary values), asserting the
  real `config.h` H-bridge pins (PWM + In1/In2 direction).
- `tests/test_motor.cpp` — `Motor::drive/brake/standby` and the
  `forward/back/left/right/brake` free functions.
- `tests/test_bat_voltage.cpp` — the battery voltage-divider math
  (`getBatVoltage()`, extracted from `tankie.ino` into
  [tankie/batt.cpp](../tankie/batt.cpp)).
- `tests/test_wifimanager.cpp` — the WiFi config blob codec + EEPROM adapter
  ([tankie/wificfg.cpp](../tankie/wificfg.cpp), issue #54): encode/decode
  round-trip, the CRC32 (known IEEE vector), and the blank-sector /
  corrupt-byte / bad-magic / wrong-version / oversized-field / truncated-blob
  rejection paths, plus the EEPROM save→load, wipe, and "survives an fs-OTA
  wipe" round-trips.
- `tests/test_set_wifi.cpp` — the `set_wifi` / `get_wifi` / `reboot` serial
  commands (issue #56) against the REAL codec + EEPROM shim: a save lands the
  config in the EEPROM sector (read back via `wifiCfgLoad`) and sets the
  reboot-pending flag, `reset:true` clears the Wi-Fi fields (the OTA login is kept), malformed input
  (missing/empty ssid, oversized ssid/pass, bad ip/gateway) is rejected with
  no save, a full-cap (64-char ssid+pass) line is not truncated (`lineBuf_`
  128→256), and `get_wifi` returns ssid/mode/ip (no password).
- `tests/test_serialproto.cpp` also covers `hello` proto 2, the `hello`
  request command (issue #212: re-sends the hello line, no motion, no state
  change) and the `set_stream` removal (a `set_stream` line takes the unknown-command path:
  no ack, no error, no `stream_url` in `state`) (issue #200).
- `tests/test_reboot_guard.cpp` — the motors are stopped before the reboot
  delay and before the restart (serial `reboot` and the config portal).

## Protocol-contract harnesses (AI / bridge)

- `tests/ai_control_json_harness.py` — the LocalAI client
  (`ai-control/LocalAI/ai_control.py`) with stubbed deps: every outgoing
  message is a contract JSON object (drive / pan / tilt / pan-rel / tilt-rel /
  center / sweep), the AUTO_PROFILE speed + steer clamp is applied, the
  control loop re-issues the combined drive object, and the
  state/watchdog broadcasts parse (issue #38, #31).
- `tests/bridge_auto_profile_harness.py` — the Pi bridge daemon
  (`raspberry_pi/serial_bridge/bridge.py`) with stubbed serial/yaml: the
  autonomous drive profile clamps speed/steer for AI sources (`src` brain/ai,
  and reports `clamped`), `human_profile` clamps human sources when enabled,
  the keep-alive re-sends the clamped values, `src` never reaches the serial
  wire, and the pan-rel / tilt-rel / center / sweep commands dispatch the
  correct NDJSON line with validation (issue #31, #192).
- `tests/bridge_proto_harness.py` — the Pi bridge daemon's protocol version
  check (issue #200, #144) through the real reader loop: a `hello` with
  proto 2 sets `proto_ok` true; proto 1, a missing or a non-integer proto logs
  an error, sets `proto_ok` false and refuses motion (`code` proto) while stop,
  a zero drive and state still work; motion is allowed before the first hello;
  a mismatch clears a running drive; no `set_stream` is ever written; start()
  has no stream thread; the watchdog health check still covers the reader and
  socket threads. Issue #212: start() sends one `hello` request, the writer
  loop re-sends it once after 3 s with no hello (and never after one), and a
  restarted bridge learns the proto from the reply. A state write that raises
  during a mismatched hello still sends the stop and keeps the reader alive.
  The mismatch path waits for a dispatcher that holds `_active_drive_lock`.
- `tests/bridge_watchdog_harness.py` — the Pi bridge daemon's systemd notify
  (issue #194): `READY=1` / `STOPPING=1`, `WATCHDOG=1` pings from the writer loop
  only while healthy, no-op without `NOTIFY_SOCKET`, the `@` abstract socket form,
  and no exception when the socket is gone. Uses a fake `NOTIFY_SOCKET`.
- `tests/bridge_wifi_harness.py` — the Pi bridge daemon's `set_wifi` /
  `get_wifi` / `reboot` dispatch (issue #56) with stubbed serial/yaml: each
  command hands the exact NDJSON line to the serial port, `set_wifi` without
  a ssid (and without `reset`) is rejected, and unknown commands still error.
  `set_wifi` is acked by the ESP (issue #178): an ESP error, a missing ack and a
  link drop after the ack are all checked; non-ASCII goes out as raw UTF-8;
  control characters and over-long lines are refused before sending; and the
  password stays out of the reply, the logs and `state.json`.
- `tests/wlan0_watchdog_harness.sh` — the Pi WiFi watchdog
  (`raspberry_pi/wlan0-watchdog.sh`) with PATH-shimmed ip/lsmod/rmmod/
  modprobe/systemctl/sleep/reboot: healthy no-op, fresh-load recovery
  (module not loaded), correct rmmod order (brcmfmac_wcc before brcmfmac),
  bounded reboot after 3 failed ticks, counter reset on recovery, corrupt
  counter sanitization, and static rmmod-order check (issue #68).
## Run locally (any machine with g++, node, python3)

```sh
bash tests/run_tests.sh
python3 tests/ai_control_json_harness.py        # LocalAI client JSON protocol
python3 tests/bridge_auto_profile_harness.py    # bridge auto-profile + new commands
python3 tests/bridge_proto_harness.py           # bridge proto 2 check, motion refused on mismatch (issue #200)
python3 tests/bridge_wifi_harness.py            # bridge set_wifi/get_wifi (wifi reply) /reboot (issue #56, #199)
python3 tests/bridge_cli_wifi_harness.py        # tankie-serial wifi: no password in argv (issue #199)
python3 tests/bridge_watchdog_harness.py        # bridge systemd notify / watchdog (issue #194)
bash tests/wlan0_watchdog_harness.sh            # Pi WiFi watchdog recovery ladder (issue #68)
```

The tests compile the real firmware `.cpp` files against a minimal Arduino
shim ([tests/shims/Arduino.h](../tests/shims/Arduino.h)) and exit non-zero on
any failure.

## CI jobs ([.github/workflows/tests.yml](../.github/workflows/tests.yml))

- `unit-tests` — the host-side firmware suite above.
- `python-checks` — `py_compile ai-control/LocalAI/ai_control.py` and a
  `pip install -r requirements.txt` smoke (issue #19).
- `brain-tests` — the AI brain offline suite (see
  [tests/brain/README.md](../tests/brain/README.md)). It includes
  `test_ui_config_drift.py`, which checks the Pi UI config schema against the
  brain config, the bridge `DEFAULTS` and the shipped templates (issue #199).
- `ui-tests` — the Pi UI suite (`tests/ui/`, FastAPI TestClient, fake bridge
  socket; run locally with `bash tests/run_ui_tests.sh`). See
  [raspberry_pi/README.md](../raspberry_pi/README.md#pi-ui-control-and-config-page).
- `bridge-safety` — bridge safety invariants.
- `ui-tests` also runs the latency tool's tests (`tests/ui/test_latency_tool.py`,
  see [tools/latency/README.md](../tools/latency/README.md)).
- `vlm-bench` — the VLM benchmark harness (see
  [tools/vlm-benchmark/README.md](../tools/vlm-benchmark/README.md)).
- `firmware-build` — compiles the complete sketch with arduino-cli
  (esp8266 core 3.1.2, `esp8266:esp8266:d1_mini`,
  `-DELEGANTOTA_USE_ASYNC_WEBSERVER=1`) so the sketch can never break the
  build/flash path used on the tank Pi.
- `pi-install-check` / `platformio-build` — the Pi installer and a
  PlatformIO firmware build.

## Full setup checklist (manual)

Hardware-only checks have no CI job. For a setup from scratch, run the
[full setup checklist](../tests/manual/full_setup_checklist.md) in order. It is
the recommended first run after a fresh install.

## Not covered (intentionally)

The network stack itself (the shims in [tests/shims/](../tests/shims/) are
compile-only stubs — no real sockets) and hardware-in-the-loop / OTA
behavior. The ESP has no WebSocket handler any more (#200); the serial command handler
is covered by `tests/test_serialproto.cpp`.

---

## See also
- [Serial control protocol](serial-protocol.md) — the contract the harnesses assert
- [AI control](ai-control.md) — the AI client under test
- [Brain tests (sub-README)](../tests/brain/README.md) · [Manual tests (sub-README)](../tests/manual/README.md)
- [Full setup checklist (manual)](../tests/manual/full_setup_checklist.md)
- [Tankie (home)](../README.md)
