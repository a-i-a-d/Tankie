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

## Recording human driving (issue #196)

Off by default (decision A10 in #187). When it is on, the brain stores training
data while a person drives: a camera frame and the human's command, sampled
while drive mode is `human`. The brain is paused in that mode, so it never sends
or decides anything during recording.

**Privacy:** the recording stores camera frames. These can show people, rooms
and private places. Turn it on only where that is acceptable, and delete the
files when you no longer need them.

**How to enable it** (in `/etc/tankie/brain.yaml` on the Pi, then
`sudo systemctl restart tankie-brain`, or with the env vars):

| key | env var | default | meaning |
|---|---|---|---|
| `record_human_drive` | `TANKIE_RECORD_HUMAN_DRIVE` | `false` | master switch |
| `record_human_hz` | `TANKIE_RECORD_HUMAN_HZ` | `2` | samples per second while recording (0 < hz <= 10) |
| `record_human_max_mb` | `TANKIE_RECORD_HUMAN_MAX_MB` | `500` | size limit for the files, in MB (>= 1) |
| `record_human_min_free_mb` | `TANKIE_RECORD_HUMAN_MIN_FREE_MB` | `200` | recording pauses while the disk has less free space than this, in MB (>= 0; 0 turns the check off) |

A value out of range, or a non-boolean `record_human_drive`, falls back to the
default with a warning in the log. A non-boolean `record_human_drive` (for
example `maybe`) means off.

**Where the files go:** in `data_log_dir` (default `/var/lib/tankie/brain`),
next to the AI data log:

- `human_drive.jsonl`: one JSON object per line (the format below).
- `human_drive_frames/<name>.jpg`: the frame each line refers to. JPEG, scaled
  to at most 480 px wide, quality 75.

**Permissions:** camera frames are private. `human_drive_frames/` is created
as mode `0700` (and tightened if it already exists wider), and the JSONL and
frame files are `0600`, so only the brain's user can read them. The parent
`data_log_dir` is not changed.

**Line format** (`HumanDriveSample` in `raspberry_pi/brain/schemas.py`; unknown
keys are rejected):

```json
{"ts": "2026-12-04T12:00:00.123456Z", "frame": "1765000000123-1a2b3c4d.jpg",
 "speed": 30, "steer": -12, "pan": 90, "tilt": 70,
 "drive_mode": "human", "camera_mode": "human", "maintenance": false}
```

- `ts`: UTC time of the sample.
- `frame`: a bare file name inside `human_drive_frames/`.
- `speed`, `steer`: the last values the ESP reported (`-255..255`); `null` if
  not reported yet. These are what the human commanded, as applied by the tank.
- `pan`, `tilt`: camera angles (`0..180`); `null` if unknown.
- `drive_mode`, `camera_mode`, `maintenance`: the bridge control modes at that
  moment.

**What is recorded:** a sample is kept only when the tank is moving (`speed` or
`steer` non-zero), or the camera moved since the previous human sample. Idle
samples (tank stopped, camera at rest) are skipped, to save space.

**Label freshness:** `speed` and `steer` come from the bridge's last report of
the ESP, which lags by up to about 1 s (the ESP reports at 1 Hz and on change),
and which is not cleared when the link drops. So the recorder:

- records nothing while the bridge reports `link_up: false`;
- records nothing for 1 s after drive first reads `human` (the AI's last speed
  may still be in the report then). The window restarts for each human session.

A sample's `speed`/`steer` can therefore be up to about 1 s behind the frame.

**Limits and failures:**

- **Size:** `record_human_max_mb` caps the JSONL file plus the frames. At the
  limit, recording **stops and does not rotate or delete**; it logs one warning.
  To record again, move the files away or raise the limit, and restart the
  brain. The count includes the files already there at start, so a restart does
  not reset the budget.
- **Free space:** the disk's free space is measured every 10 s. Below
  `record_human_min_free_mb` recording **pauses** (no frame is grabbed or
  encoded) and resumes by itself when space is back. Each pause and resume is
  logged once. This protects the SD card, which the state files and logs share.
- **Write errors** (disk full, permission error): the sample is dropped, the
  partial frame is removed, and recording **backs off for 30 s** (no retry, no
  re-encode in between). The error is logged at most once a minute.
- **Camera or encode errors** (camera missing): the sample is skipped, the
  error is logged at most once a minute, and recording goes on.
- **Leaving human mode** stops recording on the next sample tick (at most one
  tick, 0.5 s at 2 Hz, plus the mode poll interval).
- **Status:** `Brain.state()` (the MCP `state()` tool) reports `human_recording`
  (enabled, recording, paused for low space, back-off, samples, skipped
  counts, write errors, bytes used against the limit). The live state file
  (below) carries the same counters, and the Pi UI status panel shows them.

**Not yet:** the bridge's `last_command` does not carry its source (`src`), so
the recording uses the ESP's `last_state` values. Adding `src` to
`last_command` would let the recording tell human from AI commands directly; it
is a follow-up that touches the bridge.

## Live state file (issue #210)

While it runs, the brain writes `Brain.state()` to a small JSON file, by default
`/run/tankie/brain_state.json` (`brain_state_file` in `brain.yaml`, env
`TANKIE_BRAIN_STATE_FILE`). The path is on tmpfs, so the writes cost no SD-card
wear. The Pi UI control tab and `brain_cli state` read it.

- **Writes:** at most every 500 ms, and soon after a change (a mode switch, or a
  new VLM decision). A heartbeat write happens at least every second, so the
  file stays fresh while nothing changes. Each write is atomic: a temp file in
  the same directory, then `os.replace`, mode 0644. A writer thread does the
  file I/O, outside every lock, so a disk write never delays a loop. The writer
  reads the cached control modes, so it adds no bridge traffic.
- **Contents:** the `Brain.state()` snapshot (`tank`, `task`, `pending_action`
  with its age, `last_vlm` (time, action, reason, latency, error),
  `last_reflex`, `modes`, `health`, `liveness`, `config`, `human_recording`),
  plus `version` (the schema, now 1) and `written_at` (epoch seconds).
- **Secrets:** keys whose names look like credentials (`api_key`, `token`,
  `password`...) are removed before the write, at any depth. The API key is
  never written.
- **Failures:** a failed write is logged at most once every 30 s and the writer
  carries on. The brain never stops because the file cannot be written.
- **Staleness:** a reader treats the file as stale when it is missing, older
  than about 2 s, malformed, or another schema version. The UI then shows
  "brain not running". `brain_cli state` falls back to the files it can read
  and labels the output `source: "files"` (with `live_reason`). A fresh file
  gives `source: "live"`.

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
  `TANKIE_STATE_FILE` (see [serial-protocol.md](serial-protocol.md)).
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
