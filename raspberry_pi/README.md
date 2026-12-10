← [Tankie](../README.md) · [Docs index](../docs/README.md)

# Raspberry Pi (Tankie) — video streaming

This directory contains everything for the **Raspberry Pi Zero 2 W** part of
Tankie: the camera video-streaming stack (mediamtx) that feeds both the human
remote-control UI and the AI perception loop.

The ESP8266 in the rest of the repo handles motor / servo control. The Pi is a
separate box bolted on top whose only job here is to turn the CSI camera
(Sony IMX708 / Camera Module 3) into low-latency, on-demand video streams.

## What is in this directory

| File | Purpose |
|------|---------|
| `setup.sh` | Idempotent installer. Downloads the pinned, self-contained `mediamtx` binary (now in `/usr/local/mediamtx`, config in `/etc/tankie/`), enables the CSI camera, installs the ESP8266 toolchain and firmware libraries (`arduino-cli`, the esp8266 core, ElegantOTA, ESPAsyncTCP, ESPAsyncWebServer), and installs the streaming stack **plus the serial-bridge stack and the AI brain service** system-wide (daemon, CLI, config, unit — no repo checkout needed at runtime). It ends by printing one summary (Web UI URL and default login, camera streams, driving and firmware commands, service status and logs), after the warnings. Run with `sudo bash setup.sh` (add `--reset-config` to also replace `/etc/tankie/serial_bridge.yaml` and `/etc/tankie/brain.yaml`, backing up the current files to a `mktemp` name, `<file>.bak.XXXXXX`). |
| `build.sh` | Build the ESP8266 (D1 Mini) firmware **and the LittleFS data partition** with arduino-cli (esp8266 core) → `tankie.ino.bin` + `tankie.ino.data.bin`. Run with `bash build.sh`. |
| `flash_serial.sh` | Build (via `build.sh`) + flash the firmware **and the LittleFS data partition** + boot-verify the ESP8266 (D1 Mini) over USB (CH340 → `/dev/ttyUSB0`). Run with `bash flash_serial.sh`. |
| `flash_ota.sh` | Flash the ESP8266 **over the air** (ElegantOTA over WiFi) — firmware + (by default) the LittleFS data partition. Run with `bash flash_ota.sh`. |
| `tests/manual/flash_ota_test.sh` | **Manual, hardware-only** OTA acceptance test from the tank Pi: joins the `tankie-esp` AP, runs `flash_ota.sh`, then restores the infrastructure WiFi. Lives in `tests/manual/` (the home for manual/hardware-only tests). Run with `bash tests/manual/flash_ota_test.sh`. |
| `conf/` | All Pi config files in one place (issue #48). |
| `conf/flash.conf` | Shared flash configuration (serial port/baud, OTA URL, AP name/password, OTA login `OTA_USER`/`OTA_PASS`, filesystem toggle). Sourced by both flash scripts; env overrides win. `setup.sh` installs it to `/etc/tankie/flash.conf` (kept if present; `--reset-config` backs it up and replaces it), which the installed helpers read. |
| `conf/mediamtx.yml` | The mediamtx configuration: two on-demand streams from the one camera (`cam` 1080p30 for humans, `cam_low` 480p15 for the AI). |
| `conf/serial_bridge.yaml` | Serial-bridge configuration (serial_port, baud, keepalive_ms, link_silence_ms, ack_timeout_ms, command_timeout_ms, command_timeout_ms_human (500 ms, human drives), control_start (drive/camera `ai`|`human`, default human), maintenance_start (default false; the CLI needs it on), state_file, socket_path). See `docs/serial-protocol.md`, "Bridge socket: control modes". Auto-discovered by `bridge.py` / `tankie-serial` as: `--config` wins, then the installed `/etc/tankie/serial_bridge.yaml`, then the checkout-relative `conf/` (dev execution). |
| `brain/` | The AI brain package (issue #72, Phase 1 T1): the Pydantic contract every later task speaks in (`schemas.py`), the single-config-source loader (`config.py`), and `requirements.txt`. Phase 1 is scaffolding only — the reflex/deliberation loops land in Phase 2 (issue #69). |
| `conf/brain.yaml` | The brain's single config source (LocalAI URL/key, models, loop rates, camera, bridge, data log, `auto_profile`, timeouts). Installed to `/etc/tankie/brain.yaml` by `brain/setup-brain.sh`. Precedence: env var > this file > built-in defaults (`brain/config.py`). |
| `brain/setup-brain.sh` | Idempotent installer for the brain service (issue #191), called by `setup.sh`: venv + deps, package copy, config (kept unless `--reset-config`), unit. See [AI brain service](#ai-brain-service-issue-191). |
| `brain/tankie-brain.service` | systemd unit that runs `python3 -m brain` (`Restart=always`, user `pi`, after the serial bridge). |
| `tests/brain/` | The brain test suite (issue #75, T4): 81 offline tests covering the schemas, the LocalAI client (mocked), and the frame grabber (fake source). Guarded by the `brain-tests` CI job. Run locally: `pip install -r raspberry_pi/brain/requirements.txt && bash tests/run_brain_tests.sh`. |
| `ui/` | The Pi UI package (issues #197, #198): a FastAPI app behind HTTP Basic auth. The Control tab (video, joystick, modes, STOP, status, task entry) over `/ws/control`; the Config tab edits the brain, bridge and UI settings (#199). Installed by `ui/setup-ui.sh`; see the Pi UI section below. |
| `ui/setup-ui.sh` | Idempotent installer for the UI: its own venv, the package copy, `/etc/tankie/ui.yaml` (only if absent), the `tankie-ui` CLI and `tankie-ui.service`. Called by `setup.sh` as a non-fatal step. |
| `ui/tankie-ui.service` | systemd unit for the UI (user `pi`, `Restart=always`, after `tankie-serial`). |
| `conf/ui.yaml` | Template for `/etc/tankie/ui.yaml` (UI host, port, bridge socket, login username). |
| `mediamtx.service` | systemd unit that runs `mediamtx` (as root) and keeps it alive (WorkingDirectory `/usr/local/mediamtx`, config `/etc/tankie/mediamtx.yml`).|
| `wlan0-watchdog.service` | One-shot recovery unit: if `wlan0` is missing, reloads the `brcmfmac` driver (unloads `brcmfmac_wcc` first, then `brcmfmac`, then reloads; fallback: restarts NetworkManager; last resort: reboots after 3 consecutive failed ticks). |
| `wlan0-watchdog.sh` | The actual check/recovery logic (health check, driver reload, NetworkManager fallback), installed to `/usr/local/bin/wlan0-watchdog.sh` and called by the service. |
| `wlan0-watchdog.timer` | systemd timer that triggers the watchdog 90 s after boot, then every 60 s. |

## The two streams

Both come from the **same** IMX708 sensor via the hardware H.264 encoder.
`rpiCameraSecondary` lets mediamtx expose a second, independently-encoded
stream from the same sensor — no re-encode, no second camera, no extra process.

| Path | Resolution | FPS | Codec | For |
|------|-----------|-----|-------|-----|
| `cam` | 1920×1080 | 30 | H.264 (hardware) | human remote control |
| `cam_low` | 640×480 | 15 | H.264 (hardware) | AI / LLM perception |

Both are **on-demand** (`sourceOnDemand: yes`): the camera and the two
encoders only run while at least one client is connected, and stop ~10 s after
the last client leaves. Idle bandwidth/CPU is zero.

## Endpoints (once running)

| Use | URL |
|-----|-----|
| Human — WebRTC (lowest latency, ~<300 ms) | `http://<pi>:8889/cam/` |
| Human — LL-HLS (browser fallback) | `http://<pi>:8888/cam/index.m3u8` |
| Human — RTSP | `rtsp://<pi>:8554/cam` |
| AI — RTSP (H.264, OpenCV/ffmpeg) | `rtsp://<pi>:8554/cam_low` |
| AI — LL-HLS | `http://<pi>:8888/cam_low/index.m3u8` |
| Ops — is a client connected? | `curl -s http://127.0.0.1:9997/v3/paths/list` |

> The management API is bound to loopback only, so it is not reachable from
> the network.

## Quick start (fresh Pi)

```bash
# 1. Flash Raspberry Pi OS (64-bit) and connect the Camera Module 3 to the CSI port.
# 2. Copy this directory to the Pi (or check out the repo) and run:
sudo bash setup.sh
```

That's it. `setup.sh` handles the camera enable, the binary, the config, and
the service. If the camera was enabled for the first time, reboot once so the
driver loads and `/dev/video0` appears.

For a full setup from scratch, from the ESP flash to the end-to-end test, follow
the [full setup checklist](../tests/manual/full_setup_checklist.md).

## Why mediamtx (and why this version)

- **Self-contained binary.** The official `mediamtx` release binary embeds the
  `mtxrpicam` camera helper, `libcamera`, and the Raspberry Pi IPA configs.
  So there is **no** need to install GStreamer, ffmpeg, or libcamera from apt —
  which is exactly what makes a clean, reproducible setup on a Zero 2 W easy.
- **`rpiCameraSecondary`** (the dual-stream feature) requires mediamtx
  **≥ v1.19.2**. We pin **v1.21.1** in `setup.sh` (SHA256-verified).
- **On-demand + hardware encode** keeps the single A35-core-class Pi cool and
  the 2.4 GHz WiFi link free when nobody is watching.

## AI brain service (issue #191)

The brain (`python3 -m brain`: reflex and deliberation loops) runs as
`tankie-brain.service`, installed by `setup.sh` through `brain/setup-brain.sh`:

- Package: `/usr/local/lib/tankie/brain/`. Python deps: a venv at
  `/usr/local/lib/tankie/venv/` (Raspberry Pi OS blocks system-wide pip, PEP 668).
- Config: `/etc/tankie/brain.yaml`, read through `TANKIE_BRAIN_CONFIG`. An
  existing file is never overwritten. `sudo bash setup.sh --reset-config` (or
  `setup-brain.sh --reset-config`) replaces it and keeps a backup named
  `brain.yaml.MMDDhhmmss`.
- State and data: the live bridge state is `/run/tankie/state.json` (tmpfs —
  issue #143; the bridge writes a post-mortem copy to
  `/var/lib/tankie/state.json` at shutdown). `/var/lib/tankie/` also holds
  `task.json` and `/var/lib/tankie/brain/` (data log). Owned by `pi`.
- The unit runs as `pi` and starts after `tankie-serial.service`. It is always
  restarted when it exits.

`setup.sh` enables the service. It starts the brain only when the brain package
imports, `tankie-serial` is active and LocalAI answers `GET <localai_base_url>/models`
(3 s timeout). Otherwise it prints a warning, and the service starts at the next
boot once the prerequisites are met.

```bash
sudo systemctl start tankie-brain        # start
sudo systemctl stop tankie-brain         # stop (the brain sends a final drive 0 0)
sudo systemctl restart tankie-brain      # restart: needed after any /etc/tankie/brain.yaml change
systemctl status tankie-brain            # status
journalctl -u tankie-brain -f            # live logs
journalctl -u tankie-brain -n 100        # last 100 lines
sudo systemctl disable --now tankie-brain   # keep it from starting at boot
```

To run the brain CLI (`brain_cli`) against the installed config, export
`TANKIE_BRAIN_CONFIG=/etc/tankie/brain.yaml` first.

**Control modes (issue #195).** The brain follows the bridge's drive and camera
modes. While drive is `human` (or the bridge can't be read) it sends nothing and
makes no VLM calls. A switch to human cancels the task, or keeps it when
`human_mode_task: pause` is set in `brain.yaml` (env `TANKIE_HUMAN_MODE_TASK`).
While camera is `human` the brain drives on but sends no pan/tilt. The old
`reflex_idle_keepalive` option is gone: a key left in `brain.yaml` is ignored,
with a warning in the log. `brain_cli state` shows the modes from the bridge's
state file. When the brain's live state file is fresh it prints that instead
(`source: "live"`); otherwise it prints the files view (`source: "files"`).

**Human-drive recording (issue #196).** Off by default. Set `record_human_drive: true`
in `brain.yaml` (env `TANKIE_RECORD_HUMAN_DRIVE`) to store a camera frame and the
human's command every `record_human_hz` seconds while drive is `human`, in
`/var/lib/tankie/brain/human_drive.jsonl` (frames in `human_drive_frames/`), up to
`record_human_max_mb` (500 MB), and pauses below `record_human_min_free_mb` (200 MB)
of free disk space. The files are private (0600). They hold camera frames: see
[docs/ai-control.md](../docs/ai-control.md#recording-human-driving-issue-196).
The same settings are in the Config tab (Brain group).

**Live state file (issue #210).** The brain writes its state (task, pending
action, last VLM decision, reflex result, modes, recording) to
`/run/tankie/brain_state.json` (`brain_state_file` in `brain.yaml`) about twice a
second. It is on tmpfs, so there is no SD-card wear. The Pi UI control tab reads
it, and `brain_cli state` prints it while it is fresh (`source: "live"`). Details
in [docs/ai-control.md](../docs/ai-control.md#live-state-file-issue-210).

## Pi UI (control and config page)

The Pi UI is a small FastAPI app (`ui/`, served by uvicorn) with the human
control page. The Control tab is described below (issue #198). The Config tab
is described further down (issue #199).

| Item | Value |
|------|-------|
| URL | `http://<pi>:8090/` (any interface, `host: 0.0.0.0`) |
| Port | `8090` (set `port:` in `/etc/tankie/ui.yaml`). 8080 is avoided: it is the LocalAI default in this repo |
| Login | HTTP Basic, one user. Default **`Tankie` / `Tankie`**. **Change it on the first use.** |
| Other endpoints | `GET /api/state` (bridge state, `503` JSON when the bridge is down), `WS /ws/control` (the control tab), `WS /ws/ping` (auth check) |
| Service | `tankie-ui.service` (user `pi`, `Restart=always`, after `tankie-serial`) |
| Config | `/etc/tankie/ui.yaml` (installed only if absent; re-runs never overwrite it) |
| Venv / code | `/usr/local/lib/tankie/ui-venv` and `/usr/local/lib/tankie/ui` |

Everything is behind the login: pages, static files, the API, and WebSockets.
There is no HTTPS, session, or role support (decision D19). Run the UI over a
trusted network only. The login is HTTP Basic, which sends the password with
each request, so do not expose port 8090 to the internet.

**Change the password** (stored as a salted scrypt hash, never in plain text):

```bash
sudo tankie-ui set-password                 # prompts twice
sudo tankie-ui set-password --username robot   # also changes the username
printf '%s\n' 'my-new-password' | sudo tankie-ui set-password --password-stdin
sudo systemctl restart tankie-ui            # the running server reads the config at start
```

**Install needs binary wheels.** `setup-ui.sh` installs `ui/requirements.txt` (fully pinned) with pip. On a Pi the default index is piwheels, which has the aarch64 and armv7l wheels for `pydantic-core` (Rust) and `PyYAML`. If the install ever tries to compile something, the index is wrong: check `pip config list` on the Pi.

A password must be 8 to 256 characters. A username must be 1 to 64 characters, with no `:` (Basic auth could never log it in) and no control characters. The CLI takes relative `--config` paths as given. `tankie-ui set-password` rewrites
`/etc/tankie/ui.yaml`. It keeps the file's owner and mode, but YAML comments
are not kept.

**Install, start, stop, logs:**

```bash
sudo bash raspberry_pi/ui/setup-ui.sh      # idempotent; setup.sh runs it too
systemctl status tankie-ui
sudo systemctl restart tankie-ui
sudo systemctl stop tankie-ui              # the tank is not affected: the bridge stays up
journalctl -u tankie-ui -f
```

**Run from a checkout (dev):** `cd raspberry_pi && python3 -m ui --config conf/ui.yaml`
(needs `pip install -r ui/requirements-test.txt`; on Raspberry Pi OS the default index is piwheels, which provides the binary wheels). Tests: `bash tests/run_ui_tests.sh`.

### Control tab (issue #198)

The Control tab shows the camera (the mediamtx WebRTC page at
`http://<the host you opened>:8889/cam/`) in the middle, with the drive joystick
on its left and the camera joystick on its right (on a phone, the video is on top
and the two joysticks sit side by side below it). Both joysticks take touch or
mouse, and the arrow keys when focused. The drive stick springs back to neutral
on release. The camera stick holds its position, and Center returns it to 90/90.
The drive and camera mode switches (AI / Human),
the maintenance toggle, a status panel, task entry, and a big **STOP** bar
that is always visible. The page talks to the bridge only through the UI
backend (`/ws/control`, one JSON message per frame). The backend sends every
command to the bridge with `src: ui`. Its state comes from the bridge: the
mode buttons show what the bridge reports, not a local toggle.

**Driver and watcher.** Only one browser at a time drives. The driver is the
browser that switched drive to Human, or that sent a drive while drive was
already Human and nobody was driving. Other logged-in browsers are watchers:
they see the state and STOP, and the page shows "Watching" with a **Take over**
button. Take over is explicit, so a second tab never takes the stick by itself.
Taking over stops the tank first. After a driver is lost, or after a kill
switch, nobody gets the stick by just moving it: someone must press Take over.

**STOP** works from any browser.
- In AI drive mode it is the kill switch: the bridge moves drive to Human.
- In Human drive mode it is a plain stop. The driver's stick must return to
  neutral before it drives again (a held stick cannot restart the tank).
- Ordering: the backend sets the stop latch first, so no new drive or keep-alive
  is sent after it. Motion writes (drive, keep-alive, stop) share one lock. A
  drive already in flight finishes before the stop, and the stop is the last
  motion command. Each write is bounded by `bridge_timeout_s`.

**Keep-alive and disconnect.** The bridge drops a human drive 500 ms after the
last refresh. While the joystick is held, the browser sends the drive every
100 ms, and the backend re-sends the held drive every 200 ms, but only while
those drive messages keep arriving (within 300 ms). A heartbeat alone never keeps
motion going. On release, and whenever the controls are disabled, the browser
sends `drive 0 0` once; if the bridge is down, the backend zeroes its drive first. The browser sends a heartbeat every 250 ms. If the
driver's socket closes, or the driver sends nothing for more than 1 s, the
backend sends `stop` at once. Then, per `on_driver_disconnect` in `ui.yaml`:
- `stay_human` (default): the tank stays stopped, drive stays Human, and AI stays
  locked out until someone switches back;
- `switch_to_ai`: after the stop, the backend sends `control drive=ai`.

**Camera operator.** Camera control has its own role, separate from the
driver (#187). The camera operator is the browser that switched camera to
Human, that pressed **Take over camera**, or that first sent a pan, tilt or
center while camera was Human and nobody held the role. Only its pan, tilt and
center reach the bridge, and only while camera is Human. So a human can aim the
camera while the AI drives. The operator may be a different browser from the
driver. Losing the camera operator (closed socket or heartbeat timeout) only
frees the role: no stop and no mode change. The page shows drive and camera
roles separately, each with its own take-over button.

A stop does not touch the camera role. Nothing else is queued for the bridge,
so a late drive from a lost browser is refused.

**Task entry.** The task box writes the brain's task file (`task_file` in
`ui.yaml`, default `/var/lib/tankie/task.json`) the same way `brain_cli task`
does. Send with the box, clear with **Clear**. The page shows the task the file
holds.

**Status panel (issue #210).** The panel shows the bridge link, battery, speed
and steer, the watchdog, the roles, and the brain: its task, its pending action
(command, values, reason, age), the last VLM decision (time, action, reason,
latency), the last reflex result, the brain's view of the drive and camera
modes (and whether it is paused, and why), and the recording status. The brain
values come from the live state file (`brain_state_file` in `ui.yaml`, default
`/run/tankie/brain_state.json`), read at most twice a second. If the file is
missing, older than about 2 s, or unreadable, the panel shows **brain not
running** (a malformed file is logged once every 30 s). The values are shown as
text, never as HTML, because the VLM's reason is free text.

**Limits.** The bridge is still the safety net for the serial link, and this is
a hobby robot on a trusted network.

**Brain package dependency.** The task box imports `brain/task_file.py`, and
the status panel imports `brain/live_state.py`, both stdlib-only modules. The UI venv does not need the brain's packages. The UI finds
it through `PYTHONPATH=/usr/local/lib/tankie`, where `setup-brain.sh` installs
the package. If the brain is not installed, the UI still starts, and task entry
reports "the brain package is not installed" instead.

## Config tab (issue #199)

The Pi UI's **Config** tab edits the settings that are not live on the Control tab. It is behind the same login.

| Group | File | What it edits | Applies |
|---|---|---|---|
| Brain | `/etc/tankie/brain.yaml` | model names (VLM, detection, STT, TTS), `reflex_hz`, `deliberate_hz`, `pending_drive_ttl_s` (0.1–30 s), `deliberate_max_decision_age_s` (0.1–120 s), `timeouts.chat_s`, `timeouts.vlm_chat_s`, `human_mode_task` (cancel/pause), human-drive recording (`record_human_drive` on/off, default off; `record_human_hz` 0.01–10; `record_human_max_mb` ≥ 1; `record_human_min_free_mb` ≥ 0) | after `sudo systemctl restart tankie-brain` |
| Bridge | `/etc/tankie/serial_bridge.yaml` | `auto_profile` and `human_profile` (enabled, max_speed, max_steer), `control_start` (drive/camera), `maintenance_start`, `command_timeout_ms_human` (400–2000 ms; lower values may cut out on Wi-Fi jitter) | after `sudo systemctl restart tankie-serial` |
| UI | `/etc/tankie/ui.yaml` | `on_driver_disconnect`; username and password | at once; a login change asks you to log in again |

- Each group has its own **Save**. Invalid values are refused with a message next to the field, and nothing is written.
- The page shows the restart command after a brain or bridge save. The UI runs as user `pi`, so it cannot restart the services itself.
- The config tab never shows the password hash. A login change needs the current password.
- Saves are atomic (temp file in the same directory, then rename). Keys the form does not know are kept. **YAML comments in these files are lost on the first save from the tab**, so keep notes elsewhere.
- No rollback and no audit trail (decision D20).

**ESP card (issue #199, part 2).** The Config tab's ESP card has two forms, both behind the login.
- **Wi-Fi.** It shows the ESP's current ssid, mode and IP (`get_wifi`; the ESP's reply, no password).
  The form sends `set_wifi` with a new SSID, password and optional static IP and gateway. "Reset Wi-Fi"
  sends `set_wifi` with `reset:true`. Both ask for confirmation. Saving **reboots the ESP** to apply
  the config. If the ESP cannot join the network, it starts its setup AP `tankie-esp`, and you can
  set Wi-Fi again from this card over the serial link.
- **OTA password.** The form sends `set_ota_auth` with the user (1–32 printable ASCII, no `:`) and the
  password (4–64 printable ASCII). Afterwards, set `OTA_USER` / `OTA_PASS` in `/etc/tankie/flash.env`
  (root-only, `0600`) to the same values, or `flash_ota.sh` cannot log in. `/etc/tankie/flash.conf` is
  world-readable (`0644`), so it holds only non-secret defaults.

The UI checks the firmware's limits (`ui/esp.py`); the SSID is held to the 802.11 limit of 32 bytes. The bridge sends these commands as `src=ui`, which is
allowed in any control mode. The passwords are never returned by any API and never logged.
HTTP results: 200 ok; 422 a refused value (`errors` names the field); 403 the bridge's source gate;
504 the ESP did not answer in time; 503 the serial link is down; 502 another ESP error.
- Validation: `raspberry_pi/ui/settings.py` holds the schema (stdlib and PyYAML only, so the UI venv does not need the brain's dependencies). `tests/brain/test_ui_config_drift.py` runs in the brain venv and fails if a default, a choice, or a shipped template drifts from `brain/config.py`, `serial_bridge/bridge.py` `DEFAULTS` or `CONTROL_MODES`.

**File permissions.** The installers hand the three editable files to the UI user, `pi` (owner `pi:pi`): `brain.yaml` and `serial_bridge.yaml` are `0644`, and `ui.yaml` is `0600` because it holds the password hash. `/etc/tankie` is `root:pi 1775` (sticky). Because it is sticky, `pi` can replace only the files it owns there. `mediamtx.yml`, `flash.conf`, `flash.env` and the `--reset-config` backups stay root-owned and are not writable by `pi`. `flash.env` is `root:root 0600` because it can hold `OTA_PASS`. The sticky bit matters: `mediamtx` runs as root and reads `mediamtx.yml`, and `flash.env` is sourced by root scripts. Re-running the installers fixes the owners and modes of existing files. `setup.sh --reset-config` gives the serial config to `pi` too. **Known trade-off:** a compromised UI process (user `pi`) can change these three files, but not the root files. Removing that write access needs a root helper; it is planned in #219. **Root-run writes in `/etc/tankie`.** `pi` can still create new names in that directory, so root never writes to a predictable name there. A `--reset-config` backup is made with `mktemp` (a unique name, created by root) and copied with `cp -P`, so a planted symlink is copied as a link and never followed. `flash.env` is written through a root temp file and renamed into place, and a symlink at that path is removed first. The flash scripts (`build.sh`, `flash_serial.sh`, `flash_ota.sh`) source `flash.env` only if it is a regular file owned by root and not group- or world-writable; otherwise they warn and ignore it. A run as a user who cannot read the 0600 file (any run that is not root) warns and skips it, so the OTA login then comes from `conf/flash.conf` or the environment.

## Serial bridge service (issue #194)

`tankie-serial.service` runs `serial_bridge/bridge.py`, the only path to the ESP8266
motor controller. It is `Type=notify` with `WatchdogSec=5` and `Restart=always`.

- **Start-up:** the bridge sends `READY=1` only after the serial port is open and the
  Unix socket (`/run/tankie/bridge.sock`) is listening. `systemctl start` waits for
  that signal.
- **Watchdog:** the bridge's writer loop (the 250 ms keep-alive and the command
  timeout) sends `WATCHDOG=1` at most every 2.5 s, half of `WatchdogSec`. It sends a
  ping only while the bridge is healthy: the reader and socket threads are alive and
  the writer loop is not stuck. If one of these fails, the pings stop, and systemd
  restarts the bridge after 5 s of silence.
- **Shutdown:** `systemctl stop` sends SIGTERM. The bridge sends `STOPPING=1`, a
  final `stop` to the ESP and removes its socket file.
- **Restart and motors:** during a restart no keep-alive reaches the ESP, so its
  1 s serial watchdog stops the motors. This is intended: a bridge that cannot
  keep the link alive must not drive. A restart takes about `RestartSec` (2 s) plus
  start-up time. The bridge removes a stale socket file itself, so no manual cleanup
  is needed. Check the restarts with the commands below.
- **Logs:** a watchdog restart is logged by systemd as `Watchdog timeout (limit 5s)!`,
  followed by the restart. The bridge's own log lines are in `journalctl`.

```bash
systemctl status tankie-serial              # state and the last start/stop times
journalctl -u tankie-serial -f              # live logs
journalctl -u tankie-serial -n 100          # last 100 lines
journalctl -u tankie-serial | grep -i "watchdog\|Stopping\|Started"   # watchdog restarts
sudo systemctl restart tankie-serial        # restart (the motors stop until the link is back)
```

Keep `keepalive_ms` well below `WatchdogSec / 2` (2500 ms). The watchdog pings from the
writer loop, so a longer keep-alive period would make the pings late.

`link_silence_ms` (default 3000) is the ESP-liveness window (issue #144): when no line
arrives from the ESP for that long, the bridge marks the link down and fails closed - the
active drive is cleared, the drive mode switches to human and one stop is written - and
the UI and CLI show `link_up: false`. Every received line refreshes the window; `0`
disables the check. Keep it comfortably above the ESP's 1 Hz state-line period.

## Control-path latency (issue #202)

`tools/latency/measure_latency.py` measures the software latency of the human
control path (UI WebSocket round trip, bridge socket round trip, and the
bridge→ESP ack with an opt-in zero drive). Run it with the UI venv's Python
(`/usr/local/lib/tankie/ui-venv/bin/python`) in each scenario (idle, brain
running, streaming), and append each run to a JSON-lines file to compare. It
never moves the tank. See [tools/latency/README.md](../tools/latency/README.md).

## WiFi watchdog

The Pi Zero 2 W's on-board WiFi (`wlan0`, BCM43430B0 / `brcmfmac`) has a
known firmware bug: the firmware can crash, tear down `wlan0`, and the
interface is never re-registered — leaving the Pi unreachable (diagnosis
in [\#1](https://github.com/a-i-a-d/Tankie/issues/1)). Since `wlan0` is
now the Pi's **only** uplink, `setup.sh` installs a watchdog that
self-recovers:

- `wlan0-watchdog.timer` fires 90 s after boot, then every 60 s.
- Each tick runs `wlan0-watchdog.service`, which calls `wlan0-watchdog.sh`
  (installed to `/usr/local/bin` by `setup.sh`); the script checks
  `ip link show wlan0`.
  - **healthy** → exits immediately (no-op, resets the failure counter).
  - **missing, module not loaded** → fresh `modprobe brcmfmac`
    (a crash can leave the module fully unloaded; a fresh load recovers it
    — [#68](https://github.com/a-i-a-d/Tankie/issues/68)).
  - **missing, module loaded** → `rmmod brcmfmac_wcc` → `rmmod brcmfmac` →
    `modprobe brcmfmac` (the firmware-variant module `brcmfmac_wcc` is
    auto-loaded on top of `brcmfmac` and **holds** it, so `rmmod brcmfmac`
    alone always fails with "module busy: brcmfmac_wcc" — the correct
    unload order was found in [#68](https://github.com/a-i-a-d/Tankie/issues/68)).
  - **still missing** → `systemctl restart NetworkManager` (fallback).
  - **still missing after 3 consecutive failed ticks** → `systemctl reboot`
    (bounded last resort; the counter lives in `/run/tankie/` (tmpfs) so it
    resets on reboot). `TimeoutStartSec=120` caps a hung recovery.

```bash
systemctl status wlan0-watchdog.timer   # timer state
journalctl -u wlan0-watchdog -f         # live watchdog log
systemctl disable --now wlan0-watchdog.timer   # disable the watchdog
```

## Flashing the ESP8266 (D1 Mini) from the Pi

The ESP8266 firmware (`../tankie`) is built and flashed **on the Pi** over the
USB-serial chain — no desktop machine needed:

```
D1 Mini ── CH340 (1a86:7523) ── passive USB hub ── Pi OTG port ── /dev/ttyUSB0
```

Because the CH340 drives **EN (RST)** and **IO0 (BOOT)** from the DTR/RTS
lines, `esptool` can force the chip into download mode and hard-reset it
automatically — there is **no button dance**.

```bash
# one-time prerequisites
arduino-cli core install esp8266:esp8266   # provides the toolchain + esptool
pip3 install --user pyserial               # only for the boot check

# build only
bash raspberry_pi/build.sh

# build (if needed) + flash over USB + verify boot
bash raspberry_pi/flash_serial.sh

# ...or flash over the air (the ESP must be reachable, e.g. on the tankie-esp AP)
bash raspberry_pi/flash_ota.sh
```

OTA needs a login (issue #201). The default is `Tankie` / `Tankie` on the ESP
and in `conf/flash.conf`. **Change the defaults.** Set the ESP login with
`tankie-serial ota-auth --user <name>` (maintenance mode on; a Wi-Fi reset does not
change the login, see [docs/ota.md](../docs/ota.md#forgotten-ota-password) for recovery), then set
`OTA_USER` / `OTA_PASS` in `/etc/tankie/flash.env` (root-only, `0600`: the flash scripts read it
when run as root; any other user gets a warning and the login comes from the
environment), or in the environment for one run. `conf/flash.conf` (checkout) and
`/etc/tankie/flash.conf` (installed, `0644`) hold only non-secret defaults. `flash.conf` is looked up as
`$TANKIE_FLASH_CONF`, then `conf/flash.conf` next to the script, then `/etc/tankie/flash.conf`.
`flash_ota.sh` sends the login as an `Authorization` header from a 0600 temp
file, so it never shows in `ps`, and it does not print it. See
[docs/ota.md](../docs/ota.md).

What `flash_serial.sh` does:

1. **Build** — via `build.sh` (standalone: `tankie-build`):
   - **Firmware:** `arduino-cli compile --fqbn esp8266:esp8266:d1_mini` with
     the global flag `--build-property
     "build.extra_flags=-DELEGANTOTA_USE_ASYNC_WEBSERVER=1"`. That flag is
     **required**: ElegantOTA and the core's `WebServer` both define an
     `HTTP_GET` enum, and this is the library's documented toggle to drop one.
     Produces the merged image `tankie.ino.bin` (≈ 382 kB, bootloader magic
     `0xE9`).
   - **LittleFS data partition:** the firmware serves its index page and the
     Wi-Fi portal form (`tankie/data/`, #200: the control UI itself is on the
     Pi) from a LittleFS partition, so `build.sh` also packs that directory into
     `tankie.ino.data.bin` with the core's `mklittlefs` (page 256 / block 8192 /
     size 2072576 — the D1 Mini's default 4 MB, FS:2 MB layout, matching what the
     core's linker script bakes into the firmware).
   - Re-runs reuse the binaries while they are newer than the sources (including
     `tankie/data/`).
2. **Flash** — `esptool.py --chip esp8266 write_flash 0x0 tankie.ino.bin
   0x200000 tankie.ino.data.bin` (esptool ships inside the esp8266 core
   package): the firmware at `0x0` and the LittleFS data partition at
   `0x200000`. A full flash takes ~45 s at 115200 baud; `Hash of data
   verified` is the success marker.
3. **Verify** — reads the ESP's UART0 console and expects the firmware's
   `Battery Voltage: …` stream, proving the new firmware actually booted.

`setup.sh` installs the toolchain (arduino-cli + the esp8266 core, which ships
the xtensa compiler, esptool, and `mklittlefs`), the external firmware libraries
the sketch includes (ElegantOTA 4.0.0, ESPAsyncTCP 1.2.4, ESPAsyncWebServer 3.1.0,
installed for root in `/root/Arduino/libraries`; it prints a warning for any that
is missing) and the helpers on a fresh
system as **`tankie-build`**, **`tankie-flash`**, **`tankie-flash-ota`** and
**`tankie-flash-ota-test`** in `/usr/local/bin`, so the ESP can be built
(firmware + LittleFS data partition) and flashed — over USB or over the air —
from the Pi without the repo checkout in the way. The installed copies read
`/etc/tankie/flash.conf` (and `/etc/tankie/flash.env`), not `conf/` next to them.

Notes:

- **Cable matters.** A bad/cheap USB cable (or a loose connection) makes the
  CH340's DTR/RTS control transfers fail at the USB level
  (`failed to send control message: -71`, `ioctl(TIOCMBIS) → EFAULT`) and
  esptool dies with `Timed out waiting for packet header` — even though the
  data path looks fine. With a good cable the exact same setup works; if you
  hit that error, swap the cable first.
- **Power matters.** The ESP8266's WiFi TX bursts hit ~500 mA; if the D1 Mini
  is powered only through the passive hub + OTG, prefer powering it from the
  tank's 5 V rail and using USB for data only.
- **OTA is the recommended path** when the TB6612FNG is connected: its
  boot-strapping pins (AIN1=GPIO0, STBY=GPIO2, BIN1=GPIO15) can fight the
  CH340's attempt to force download mode, so a USB flash can hang on
  `Connecting…` (and the motors can spin at max speed) — see
  [#44](https://github.com/a-i-a-d/Tankie/issues/44). `flash_ota.sh` pushes
  the same images over WiFi via ElegantOTA (`/ota/start` → `/ota/upload`)
  with no download mode at all.
- **Fallbacks** if USB ever regresses: hold **BOOT** + tap **RST** on the D1
  Mini to force download mode manually, or use `flash_ota.sh` once the ESP is
  on a reachable network.

Full history and diagnosis: [#21](https://github.com/a-i-a-d/Tankie/issues/21).

## Notes / related issues

- The ESP8266 has no control UI or video URL any more (#200): the human
  control page moves to the Pi UI on port 8090 (control tab in #198). The old ESP web UI is kept in
  [greygoo/Tankie-RC](https://github.com/greygoo/Tankie-RC).
- The bridge no longer pushes a stream endpoint (`set_stream`, issues
  [#51](https://github.com/a-i-a-d/Tankie/issues/51) and
  [#57](https://github.com/a-i-a-d/Tankie/issues/57)). The ESP ignores it since
  protocol version 2 (#200), and the Pi UI reaches the video through mediamtx.
- The bridge checks the ESP's protocol version on `hello` (#144, #200). On a
  mismatch it refuses motion and publishes `proto_ok: false` in its state. The
  bridge asks for the hello itself on start (and once more after 3 s), so a
  restart does not need an ESP reboot (#212). See `docs/serial-protocol.md`.
- Audio (mic/speaker) is a separate concern and is being folded into the Pi
  web app; see [#20](https://github.com/a-i-a-d/Tankie/issues/20) and
  [#21](https://github.com/a-i-a-d/Tankie/issues/21).
- The full as-built Pi documentation (hardware, networking, audio, serial)
  lives in [#21](https://github.com/a-i-a-d/Tankie/issues/21).
