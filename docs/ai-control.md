← [Tankie](../README.md) · [Docs index](README.md) · *AI control*

# AI control

The [ai-control/](../ai-control/) folder contains the code that connects an AI
to the tank (see [ai-control/README.md](../ai-control/README.md) for what is
what). The AI drives the tank **through the Pi serial bridge** (see
[serial-protocol.md](serial-protocol.md)). The ESP8266 is serial-only: its
WebSocket control path and web UI were removed in #200.

## Safety & state feedback

- **Safety watchdog (firmware):** while the tank is moving under serial
  control and no drive/stop command arrives for 1 second
  (`SERIAL_WATCHDOG_MS`), the motors are stopped and a watchdog event is sent
  on the serial link as `{"type":"watchdog"}` (issue #29, #163). A stopped
  tank never fires it.
- **State feedback:** the serial link sends a state line about once a second,
  in addition to the battery voltage, in the contract shape:
  `{"type":"state","seq":N,"battery":...,"speed":...,"steer":...,"pan":...,"tilt":...,"net_mode":"sta"|"ap","net_ip":"192.168.x.y"}`
  (issue #32, #46). The `net_mode` and `net_ip` fields let a client determine
  the ESP's IP address and WiFi mode (STA vs AP) without needing the boot
  console (issue #46). Protocol version 2 (#200) removed the `stream_url`
  field and the `set_stream` command.
- **JSON protocol (ai_control.py):** the LocalAI client speaks the JSON
  protocol contract — `{"cmd":"pan","angle":N}` / `{"cmd":"tilt","angle":N}`
  for the camera and one combined `{"cmd":"drive","speed":N,"steer":M}`
  object for the drive (the legacy `key=value` dialect was retired by #32,
  issue #38).
- **Continuous control (ai_control.py):** a background control loop re-issues
  the active drive command (the combined `drive` object) every second so the
  firmware watchdog stays armed while the AI is thinking between frames.
- **Autonomous drive profile:** `ai_control.py` sends `"src":"ai"` with every
  bridge command. The bridge clamps every `drive` from an AI source to
  `max_speed = 40` (`auto_profile` in `raspberry_pi/conf/serial_bridge.yaml`),
  so a misbehaving model cannot drive the tank at full speed. Human sources
  (`ui`, `cli`: `tankie-serial.py`, manual-test layer) use `human_profile`
  instead, which is off by default, so their drives are no longer clamped by
  `auto_profile`. `ai_control.py` also pre-clamps with its own `AUTO_PROFILE`
  mirror.
  See [serial-protocol.md](serial-protocol.md#bridge-socket-src-tag-issue-192).
- **Control modes (issue #193):** the bridge accepts AI-source commands only
  while the matching mode is `ai`. `ai_control.py` (`src: ai`) needs drive and
  camera mode `ai`, and the brain (`src: brain`) needs drive mode `ai` too. The
  UI switches the mode (`control` command); a stop while drive mode is `ai` is
  the kill switch and switches drive back to human.
- **The brain honours the modes (issue #195):** it reads the bridge state. While
  drive mode is `human` (or the state can't be read) it sends nothing and makes
  no VLM calls. Switching to `human` cancels the task (`human_mode_task: cancel`,
  the default) or keeps it (`pause`; it resumes when drive goes back to `ai`).
  While camera mode is `human` it drives on but sends no pan/tilt, and the
  prompt tells the model it does not control the camera.
  See [serial-protocol.md](serial-protocol.md#bridge-socket-control-modes-maintenance-kill-switch-issue-193).
- **Pan/tilt:** the firmware clamps `pan`/`tilt` values to the 0–180 servo
  range; the AI tools already use relative moves (`up`/`down`/`left`/`right`/
  `center`) around the 90-degree center position.

## Running the brain as a service (issue #191)

On the Pi the brain (`python3 -m brain`) runs as `tankie-brain.service`, next
to the serial bridge (`tankie-serial.service`). `raspberry_pi/setup.sh` installs it. Its config is
`/etc/tankie/brain.yaml`, so **restart it after every config change**:

```bash
sudo systemctl restart tankie-brain   # apply /etc/tankie/brain.yaml (and new code)
systemctl status tankie-brain         # is it running?
journalctl -u tankie-brain -f         # logs
```

Install details, start/stop and the startup rules are in
[raspberry_pi/README.md](../raspberry_pi/README.md#ai-brain-service-issue-191).

## Configuration (issue #16)

No network endpoints are hard-coded in the AI code.

- **`ai-control/LocalAI/ai_control.py`** (LocalAI client) — one config source:
  env vars > optional `ai_control.json` (next to the script) > built-in
  defaults.

  | env var | json key | default | meaning |
  |---|---|---|---|
  | `LOCALAI_API_URL` | `api_base` | `http://localai.local:8080/v1` | LocalAI base URL (OpenAI-compatible) |
  | `LOCALAI_API_KEY` | `api_key` | `sk-0123456789` | LocalAI accepts any key or none |
  | `TANKIE_VIDEO_URL` | `video_url` | `rtsp://tankie_pi.local:8554/cam_low` | camera stream for OpenCV (fallbacks in the script) |

- **`raspberry_pi/serial_bridge/`** (Pi bridge) — `TANKIE_BRIDGE_SOCK` /
  `TANKIE_STATE_FILE` (see [serial-protocol.md](serial-protocol.md)). Its
  stream push (issue #51) is to be removed with the bridge part of #200.
- **`tankie/data/`** (ESP LittleFS) — only a static pointer page and the Wi-Fi
  portal form. The control UI is on the Pi (`http://<pi>:8090/`, #197/#198).

> **Dependencies:** the Python side is standard PyPI packages (incl. the
> `openai` SDK used only as the HTTP transport to LocalAI's OpenAI-compatible
> endpoint) — see the "Python dependencies" section in
> [build.md](build.md).

---

## See also
- [Serial control protocol](serial-protocol.md) — the transport the AI uses
- [Build](build.md) — Python dependencies (incl. `openai`)
- [AI control code (sub-README)](../ai-control/README.md)
- [Tankie (home)](../README.md)
