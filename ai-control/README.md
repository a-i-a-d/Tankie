← [Tankie](../README.md) · [Docs index](../docs/README.md)

# AI Tank Control

This folder contains `ai_control.py`, a LocalAI-based AI control client (proof of concept) that connects a multimodal LLM to the tank: camera images go to the model, and its tool calls drive the tank.

The AI brain in [`raspberry_pi/brain/`](../raspberry_pi/brain/) is the newer AI path. `ai_control.py` stays in place until the brain is deployed and tested on the tank.

# What is what?

## LocalAI

For using the tank with LocalAI, use `ai_control.py`. It is a proof of
concept at the moment.

**Configuration (issue #16):** the script reads one config source —
env vars > optional `ai_control.json` next to the script > built-in
defaults:

| env var        | `ai_control.json` key | default                        | meaning                          |
|----------------|-----------------------|--------------------------------|----------------------------------|
| `LOCALAI_API_URL`   | `api_base`  | `http://localai.local:8080/v1` | LocalAI base URL (OpenAI-compatible) |
| `LOCALAI_API_KEY`   | `api_key`   | `sk-0123456789`                | LocalAI accepts any key or none   |
| `TANKIE_VIDEO_URL`  | `video_url` | `rtsp://tankie_pi.local:8554/cam_low` | camera stream for OpenCV |

Dependencies are in `requirements.txt` (headless OpenCV; the Pi has no
display). `ai_control.json` may contain any subset of the keys above.

## Transport (issue #33)

`ai_control.py` drives the tank **via the Pi serial bridge** (`raspberry_pi/serial_bridge/`), not the ESP8266's WebSocket: commands go to the bridge daemon over the Unix socket (`/run/tankie/bridge.sock`, one JSON line in → one JSON line out) and tank state is read from the bridge state store (`/run/tankie/state.json`, tmpfs — issue #143). The bridge owns the 250 ms drive keep-alive that re-arms the ESP watchdog. Both paths are overridable via `TANKIE_BRIDGE_SOCK` / `TANKIE_STATE_FILE` for testing.

**Modes (issue #193):** the bridge only accepts `src: ai` drive and camera commands while the drive and camera modes are `ai` (`control_start` in `serial_bridge.yaml`, or the UI later). Otherwise it replies `{"ok": false, "code": "mode"}`, and the client reports that as an error. A stop while drive mode is `ai` is the kill switch (drive goes back to human).
