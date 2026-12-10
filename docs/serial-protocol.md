← [Tankie](../README.md) · [Docs index](README.md) · *Serial control protocol*

# Serial control protocol (ESP8266 over the Pi native UART0)

The ESP8266 is controlled over the Pi's native UART0 (`/dev/ttyS0` @ 921600 8N1,
wired TX→RX / RX→TX / GND→GND — the permanent control link; `/dev/ttyUSB0` is
only the USB flashing adapter) using a line-oriented JSON protocol (NDJSON) — see
[issue #29](https://github.com/a-i-a-d/Tankie/issues/29). This serial link is
the **only** control path to the ESP (#200): the ESP has no WebSocket control
and no web UI any more. The human control UI moves to the Pi (`http://<pi>:8090/`,
#197/#198).
There is no fallback control path while the Pi is down (decision in #187).
The protocol version is **2** (`hello` `"proto":2`, see
[Protocol version](#protocol-version-2-issue-200)).

## Pi → ESP (commands)

```json
{"cmd":"drive","speed":50,"steer":0}
{"cmd":"pan","angle":90}
{"cmd":"tilt","angle":30}
{"cmd":"pan-rel","delta":+20}
{"cmd":"tilt-rel","delta":-10}
{"cmd":"center"}
{"cmd":"sweep","axis":"pan","from":0,"to":180,"steps":20}
{"cmd":"stop"}
{"cmd":"set_wifi","ssid":"tankie-lan","pass":"hunter2","ip":"192.168.178.126","gateway":"192.168.178.1"}
{"cmd":"set_wifi","reset":true}
{"cmd":"get_wifi"}
{"cmd":"reboot"}
{"cmd":"set_ota_auth","user":"Tankie","password":"hunter22"}
{"cmd":"hello"}
```

## ESP → Pi (responses)

```json
{"type":"hello","proto":2,"fw":"v0.1-serial"}
{"type":"ack","seq":1}
{"type":"error","seq":2,"code":"range","field":"speed"}
{"type":"error","seq":2,"code":"overflow"}
{"type":"watchdog"}
{"type":"sweep","axis":"pan","done":true}
{"type":"state","seq":1,"battery":7.42,"speed":50,"steer":0,"pan":90,"tilt":90,"net_mode":"sta","net_ip":"192.168.1.42"}
{"type":"wifi","ssid":"tankie-lan","mode":"sta","ip":"192.168.178.126"}
```

**Request ids (issue #137).** Any command may carry an optional integer `id`,
e.g. `{"cmd":"pan","angle":90,"id":7}`. When it does, the `ack` or `error`
that answers that line echoes the same `id` (`{"type":"ack","seq":3,"id":7}`,
`{"type":"error","seq":3,"code":"range","field":"pan","id":7}`). Lines without
an `id` (the Pi's 250 ms keep-alive drive, older Pi builds) get replies without
one, exactly as before. The `id` is optional and does not change the shape of
any other message. A non-numeric `id` (e.g. a string) is ignored (not echoed); send integers only. The Pi bridge
uses this to match each reply to its own request: an `ack` or `error` without
the request's `id` never confirms that request.

## Command notes

`set_wifi` / `get_wifi` / `reboot` let the Pi — or a Pi-only agent — re-network
and restart the tank over the serial link without a browser. `set_wifi` stores
the WiFi config (ssid / pass / optional static ip + gateway, or `reset:true` to
clear the Wi-Fi fields; the OTA login is kept) in the **same reserved EEPROM sector `0x3FB000`** the config portal
uses (see [wifi-config.md](wifi-config.md)) and reboots to apply — the exact
same path, so the web and serial config paths behave identically. `get_wifi`
gets the ESP's `wifi` line back (see below). `reboot` restarts the
ESP on demand (so an agent with only serial access can reboot the tank without
power-cycling). `set_wifi`, `get_wifi` and `reboot` have been part of the
protocol since proto 1.

**`set_wifi` reply (issue #178).** The ESP acks a `set_wifi` (save or
`reset:true`) after it has stored the config and before its delayed reboot, so
the bridge waits for that ack like it does for a drive. The bridge replies:

- `{"ok":true,"note":"config stored — ESP will reboot to apply"}` after the ack.
  A link drop after the ack is the expected reboot and still gives `ok:true`.
- `{"ok":false,"error":"ESP rejected set_wifi: code=… field=…","code":…,"field":…}`
  when the ESP answers with an `error` (`missing`, `range` or `overflow`). Nothing
  is stored and the ESP does not reboot.
- `{"ok":false,"error":"no ack from ESP within N ms","code":"timeout"}` when no reply comes in
  time. The config is not confirmed, so the caller must check with `get_wifi`.
- `{"ok":false,"error":"serial link down — command not sent","code":"link_down"}`
  when the serial link is closed (nothing was written).

The password is never echoed in a reply, a log line or `state.json`.

**`get_wifi` reply (issue #199, part 2).** The bridge sends `{"cmd":"get_wifi"}`
and waits for the ESP's `{"type":"wifi","ssid":…,"mode":…,"ip":…}` line (sent
by the firmware's `emitWifi`). That line has no `id`, so the bridge matches it to
the one `get_wifi` in flight: a single slot, and one `get_wifi` at a time. A
`wifi` line with no `get_wifi` waiting (for example after a timeout) is ignored.
The bridge replies:

- `{"ok":true,"ssid":"tankie-lan","mode":"sta","ip":"192.168.178.126"}`. Only
  these three fields are returned, whatever else the line carries. A line with
  a missing or non-text field is ignored, so the wait ends in a timeout.
- `{"ok":false,"error":"no wifi reply from ESP within N ms","code":"timeout"}`
  when the ESP does not answer in time (`ack_timeout_ms`).
- `{"ok":false,"error":"serial link down — command not sent","code":"link_down"}`
  when the link is closed.

`get_wifi` is allowed from `ui`, or from `cli` with maintenance on (never from
AI sources), in any control mode. It holds no bridge lock while it waits. Until
the firmware echoes an `id` on the `wifi` line, a late `wifi` reply that arrives
after a timeout, while another `get_wifi` is waiting, would answer that one.
Both replies carry the same ESP state, so the risk is a stale value, not a
wrong command.

**Encoding (issue #178).** `ssid` and `pass` may contain UTF-8 (for example
`Café`). The bridge sends them as raw UTF-8 bytes, not `\uXXXX` escapes. The
firmware copies the bytes as they arrive and does not decode `\uXXXX`, so an
escape would be stored as the text `uXXXX`. Only `\"` and `\\` are escapes the
firmware decodes; the firmware refuses any other escape in `ssid` and `pass`
with `range`. The bridge refuses control characters (0x00–0x1f and 0x7f) in
`ssid`, `pass`, `ip` and `gateway` before sending, with
`{"ok":false,"code":"range","field":…}`, because the firmware cannot decode an
escape for them. A `set_wifi` line over the 255-byte limit below is refused
before sending with `{"ok":false,"code":"overflow"}`. The ESP caps `ssid` and
`pass` at 64 bytes each (the EEPROM blob), so a longer UTF-8 value gets `range`.
An `ssid` of 80 bytes or more does not fit the firmware's read buffer and is
reported as `missing`.

`set_ota_auth` (issue #201) sets the login for the OTA routes (HTTP Digest on
ElegantOTA `/update`, `/ota/start`, `/ota/upload` and on `/ota/powersave`;
ElegantOTA leaves `/ota/metadata` unguarded, see `docs/ota.md`). `user` is 1–32 printable ASCII
characters with no `:`; `password` is 4–64 printable ASCII characters. It is
stored in the EEPROM config sector (the same blob as the Wi-Fi config, so a
Wi-Fi change and a `set_wifi reset:true` both keep it, so only `set_ota_auth`
changes it) and
applied at once, **without a reboot**. The ESP answers with the usual ack (or an
`error` with `code:"range"` and `field:"user"` or `"password"`, or
`code:"missing"`), and it never echoes the password. The defaults are
`Tankie` / `Tankie` until a login is set. The bridge accepts this command only
from `ui`, or from `cli` with maintenance on, like `set_wifi`.

`hello` (issue #212) makes the ESP send its `hello` line again, in the same
format as at boot (`proto`, `fw`). It is read-only: no `ack`, no `seq` change,
no motion and no state change. The hello line itself is the reply, as with
`get_wifi`. The bridge sends it on start (see Protocol version). The command is
additive, so the protocol stays at 2; firmware without it ignores the unknown
command.

## Protocol version 2 (issue #200)

`proto` 2 is the first version after the ESP control split:

- **Removed:** `set_stream` (and the `stream_url` field in `state`). A
  `set_stream` line now takes the unknown-command path: the ESP ignores it
  silently. It sends no `ack` and no `error`, and `seq` does not change.
- **Removed (not part of the protocol):** the ESP WebSocket control path, the
  ESP web UI and the stream push. Their code is gone from the firmware.
  The old ESP UI is kept in [greygoo/Tankie-RC](https://github.com/greygoo/Tankie-RC).
- **Kept:** the serial commands above, `set_wifi` / `get_wifi` / `reboot`,
  the Wi-Fi config portal (port 8080) and ElegantOTA (`/update`) for recovery.
- **Bridge check (#144, #200):** on `hello` the bridge compares `proto` with
  the value it expects (`EXPECTED_PROTO` = 2 in `bridge.py`). On a mismatch,
  or a missing or non-integer `proto`, it logs an error ("protocol mismatch …
  flash matching firmware"), publishes `proto` and `proto_ok: false` in its
  state, and **refuses motion** with `{"ok": false, "code": "proto", ...}`:
  `drive` with speed or steer ≠ 0, `pan`, `tilt`, `pan-rel`, `tilt-rel`,
  `center` and `sweep`. Still allowed: `stop`, `drive 0 0`, `state`,
  `set_wifi` / `get_wifi` / `reboot`. A mismatched `hello` also clears a
  running drive and sends one `stop`. A later matching `hello` re-enables
  motion. Before the first `hello`, `proto` and `proto_ok` are `null` and
  motion is not blocked.
- **Hello request (#212):** the bridge sends `{"cmd":"hello"}` once after it
  opens the serial port, and once more if no `hello` has arrived after 3 s
  (`Bridge.HELLO_RETRY_S`). It never retries after that and never refuses
  motion on its own. So a bridge restart while the ESP keeps running learns
  the proto too, and the gap that needed an ESP reboot is closed for firmware
  with the command. Firmware without the command (older proto 2 builds) ignores
  the request, and `proto` stays `null` there. Restart the ESP (power cycle, or
  `reboot`) to get a `hello` from that firmware.

## Rules

Strict validation + clamping on the ESP (speed/steer ±255, pan/tilt 0–180,
relative deltas ±180); a command watchdog stops the motors if the link goes
quiet (`SERIAL_WATCHDOG_MS`, compile-time in `tankie/config_serial.h`). The
watchdog is armed only while the tank is moving under serial control (the last
`drive` had speed or steer ≠ 0), so a `stop` or `drive 0 0` followed by silence
emits no `watchdog` event. It emits `{"type":"watchdog"}` once per silence and
re-arms on the next `drive`/`stop`;
seq-based acks so a dead link is detectable; a hello/proto handshake catches
firmware/Pi mismatches: the bridge refuses motion on a mismatch (see
[Protocol version 2](#protocol-version-2-issue-200)).
Non-JSON lines (debug output) are ignored.

**Field parsing** (issue #159):

- **Absent vs. invalid.** A field that is not in the line is *absent*. A field
  that is present but whose value is not an integer (`"speed":"50"`, `"speed":abc`,
  `"speed":true`) or is outside the C `int` range (−2147483648…2147483647, e.g.
  `"speed":4294967551`) is *invalid*: it is never wrapped or truncated.
- **Invalid values are rejected.** The ESP8266 emits `{"type":"error","code":"range","field":F}`
  for the first invalid field (for `drive`: `speed`, then `steer`) and does **not**
  run the command. `drive` with an invalid `steer` is not applied even if `speed` is
  valid.
- **Partial `drive`:** `drive` needs at least one of `speed` / `steer`. If one of
  them is **absent**, that axis is set to **0** (not kept at its previous value) —
  e.g. `{"cmd":"drive","speed":50}` drives straight at 50 and stops steering. Send
  both fields to control both axes. This is the intended behaviour and is unchanged.
  Only a truly absent key triggers it; an invalid value does not (see above).
- **Missing required fields** (`pan`/`tilt`/`pan-rel`/`tilt-rel`/`sweep`)
  are still reported as `"code":"missing"`.
- **Strings** may contain backslash escapes; the parser skips the escaped byte
  and does not decode `\uXXXX`. A backslash at the very end of a line is an
  unterminated string, so keys after it are absent.
- **Outgoing strings:** the `ssid` in a `wifi` line is JSON-escaped (`"` → `\"`,
  `\` → `\\`, other control characters → `\u00XX`). An overlong SSID is truncated
  so the line stays valid JSON.

**Line length (issue #158).** A command line is at most 255 bytes (a trailing
`\r` from CRLF is not counted). A longer line is never truncated and run. The
ESP discards the whole line up to its newline, emits
`{"type":"error","seq":N,"code":"overflow"}` (no `field`), and does not apply
the command. The `seq` is the ESP's last applied seq, as for other errors. The
Pi bridge treats it like any other error: it reports the rejection, and the
next line is read normally. The bridge refuses a `set_wifi` line that would be
over the limit (after UTF-8 encoding and with its `id`) before sending it, with
`code:"overflow"` (issue #178).

## Steer sign convention

**Steer sign convention** ([issue #85](https://github.com/a-i-a-d/Tankie/issues/85)):
`steer > 0` = turn **RIGHT**, `steer < 0` = turn **LEFT** (the inner wheel is
the one on the turn's center side). This is the single convention used across
the whole stack — the firmware (`tankie/wheels.cpp`), the reflex brain
(`raspberry_pi/brain/reflex.py`), `ai_control.py` and the Pi UI
joystick — and matches the intuitive / VLM-output convention.

## Pan/tilt improvements (added in proto 1)

- `pan-rel` / `tilt-rel` move the servo by a delta from the current angle
  (clamped to 0–180).
- `center` sets pan=90 **and** tilt=90 in one ack.
- `sweep` steps the camera across a range non-blockingly (~2 s default,
  `steps` 1–50) and emits `{"type":"sweep","axis":...,"done":true}` on
  completion; `stop` (or an explicit pan/tilt) cancels it.

The **speed profile** is enforced in the bridge
(`raspberry_pi/conf/serial_bridge.yaml`) and depends on the command's source
(see *Bridge socket: `src` tag* below): every `drive` from an AI source is
clamped by `auto_profile`, every `drive` from a human source by
`human_profile` (`max_speed`/`max_steer`) before it reaches the ESP. The
250 ms keep-alive re-sends the clamped values. `human_profile` is off by
default (full ±255). `tankie-serial --raw` bypasses the bridge and is not
clamped.

## Bridge socket: `src` tag (issue #192)

Clients talk to the bridge over its Unix socket (`/run/tankie/bridge.sock`),
one JSON object per line. Every command may carry a `"src"` field that names
its source. It is self-declared (trust-based, not a security boundary):

| `src`  | Class   | Speed profile       | Sent by                                    |
|--------|---------|---------------------|--------------------------------------------|
| `brain`| AI      | `auto_profile`      | `raspberry_pi/brain/bridge_client.py`      |
| `ai`   | AI      | `auto_profile`      | `ai-control/LocalAI/ai_control.py`         |
| `ui`   | human   | `human_profile`     | Pi UI backend (#197, #198)                 |
| `cli`  | human   | `human_profile`     | `tankie-serial` (socket mode), manual-test bridge adapter, `flash_ota.sh` |

A missing, unknown or non-string `src` is treated as `cli` (human). `src` is
used only by the bridge to pick the speed profile and for a debug log line. It
is **never forwarded to the ESP**: the NDJSON lines written to the serial port
are the same as before.

`auto_profile` and `human_profile` both have `enabled`, `max_speed` and
`max_steer`. Before this change `auto_profile` clamped every socket `drive`;
now manual/CLI/UI drives are not clamped by `auto_profile`.

## Bridge socket: control modes, maintenance, kill switch (issue #193)

Who may drive and aim the camera is decided by the bridge. Two modes, one for
the drive and one for the camera, each `ai` or `human`:

| Mode    | Owners of drive (and camera, for the camera mode)                 |
|---------|-------------------------------------------------------------------|
| `ai`    | AI sources only: `brain`, `ai`                                    |
| `human` | `ui`; `cli` too while maintenance mode is on                      |

- Start values come from `control_start` (default `{drive: human, camera: human}`)
  and `maintenance_start` (default `false`) in `serial_bridge.yaml`. An invalid
  value falls back to `human` / `false` with a warning in the bridge log.
- **Maintenance mode** is a UI toggle, off by default. While it is on, `cli`
  counts as a human source. Manual tests and `tankie-serial` need it.
- **Only `src: ui` may switch modes**: `control` and `maintenance`. Every
  drive-mode change stops the tank and clears the active drive. A camera-only
  change writes no stop.
- **Kill switch:** a `stop` while drive mode is `ai`, from `ui` or from `cli`
  with maintenance on, stops the tank, switches drive mode to `human` and clears
  the active drive. The reply carries the new `control`. The camera mode is
  unchanged. A `cli` stop without maintenance is rejected.
- `stop` from an AI source is accepted in `ai` mode and rejected in `human` mode
  (no automated stops in human mode). `stop` from `cli` needs maintenance mode;
  in `ai` mode it is the kill switch (see above).
- `state` is always allowed. `set_wifi`, `get_wifi` and `reboot` are allowed from
  `ui`, or from `cli` with maintenance on, never from AI sources. `watchdog-test`
  is allowed only from `cli` with maintenance on.

Commands (one JSON object per line):

```
{"cmd":"control","drive":"ai","camera":"human","src":"ui"}   # either key may be left out
{"cmd":"maintenance","enabled":true,"src":"ui"}
```

- `control` replies `{"ok":true,"control":{"drive":"ai","camera":"human"}}`.
  An invalid mode value replies `{"ok":false,"error":"control drive must be ai or human"}`.
- `maintenance` replies `{"ok":true,"maintenance":true}`. Turning it off while
  `cli` is driving also clears the drive and sends a stop.
- Both publish `control` and `maintenance` to the state file (see below).

**Rejections:** a command that the mode does not allow gets

```
{"ok":false,"error":"drive is in ai mode; src=cli may not drive","code":"mode"}
```

Nothing is written to the ESP, and `last_command` is not updated. The bridge
logs the rejection at info level, at most about once a second, since the brain
may retry at 10 Hz.

**Human command timeout:** the active drive remembers its source class. A drive
from a human source (`ui`, `cli`) is stopped after `command_timeout_ms_human`
(default 500 ms) without a new `drive`; an AI drive after `command_timeout_ms`
(5 s). These automatic stops, and the ESP's 1 s serial watchdog, stay active in
both modes. The check runs once per keep-alive tick (250 ms), so a human drive
stops 500–750 ms after the last refresh.

**State:** the state file has `control: {drive, camera}` and `maintenance`.

## Pi-side bridge (`raspberry_pi/serial_bridge/`)

- `bridge.py` — daemon holding the control link (`/dev/ttyS0` by default):
  reader thread (NDJSON in, seq/ack tracking, link health), writer thread
  (250 ms keep-alive re-send of the active drive command; a `drive 0 0` is
  sent once and clears the active drive, so the keep-alive stops — issue
  #138), state store
  (`/run/tankie/state.json` on tmpfs — issue #143; post-mortem copy at
  `/var/lib/tankie/state.json`), Unix socket (`/run/tankie/bridge.sock`).
  Installed by `setup.sh` to `/usr/local/lib/tankie/bridge.py`.
- `tankie-serial` (the installed name of `raspberry_pi/serial_bridge/tankie-serial.py`) — CLI: `drive --speed 50 --steer 0`, `pan 90`, `tilt 30`,
  `pan-rel 20`, `tilt-rel -10`, `center`, `sweep --axis pan --from 0 --to 180
  [--steps 20]`, `stop`, `state`, `watchdog-test`, `wifi --ssid tankie-lan
  [--ip 192.168.178.126 --gateway 192.168.178.1]` (password prompted, or one
  line on stdin with `--pass-stdin`) / `wifi
  --reset` / `wifi` (query), `reboot` (or `--raw` to talk to the port
  directly). Installed by `setup.sh` as `tankie-serial` in `/usr/local/bin`.
- `conf/serial_bridge.yaml` — single config source (serial_port, baud,
  keepalive_ms, link_silence_ms, ack_timeout_ms, state_file, state_flush_ms,
  state_post_mortem_path, socket_path).
  Installed by `setup.sh` to `/etc/tankie/serial_bridge.yaml`;
  `--config` wins, then the installed system config, then the checkout-relative
  `conf/` (dev execution). An installed config that still pins
  `state_file: /var/lib/tankie/state.json` keeps working (the state file then
  stays on the SD card, issue #143); `--reset-config` restores the new
  defaults.
- `tankie-serial.service` — systemd unit (`Type=notify`, `WatchdogSec=5`,
  `Restart=always`, dialout group), installed by `setup.sh` to `/etc/systemd/system`.
  References only installed system paths. The bridge sends `READY=1` after the serial
  port and socket are up, `WATCHDOG=1` from its writer loop while healthy (reader and
  socket threads alive, writer loop not stuck; at most every 2.5 s), and `STOPPING=1`
  on shutdown. A stopped ping makes systemd restart the bridge. While it restarts the
  ESP's 1 s serial watchdog stops the motors. See
  [`raspberry_pi/README.md`](../raspberry_pi/README.md#serial-bridge-service-issue-194).
- `setup-serial.sh` — idempotent installer (deps, udev rule, systemd). Invoked
  by `setup.sh`; also runnable standalone for just the serial bridge.
- `tankie-ui.service` — the Pi UI (`raspberry_pi/ui/`, port 8090, HTTP Basic
  login). Its bridge calls, all with `src: ui`: `state` for `GET /api/state`
  (503 JSON when the bridge is unreachable), and on `/ws/control` the drive,
  `stop`, `control` and `maintenance` commands, plus pan/tilt/center (#198;
  only the driver's drive and the camera operator's pan/tilt/center are
  forwarded). Details in
  [raspberry_pi/README.md](../raspberry_pi/README.md#pi-ui-control-and-config-page).
- `test_serial_proto.py` — raw-port protocol test (T1–T10, incl. the pan-rel /
  tilt-rel / center / sweep commands).

```sh
sudo bash raspberry_pi/setup.sh                          # install everything (incl. serial bridge)
tankie-serial drive --speed 50 --steer 0
tankie-serial state
```

---

## See also
- [WiFi configuration](wifi-config.md) — `set_wifi` / `get_wifi` share the same EEPROM sector
- [AI control](ai-control.md) — the AI drives the tank through this bridge
- [Raspberry Pi (sub-README)](../raspberry_pi/README.md) — the Pi-side streaming + flashing stack
- [Tankie (home)](../README.md)
