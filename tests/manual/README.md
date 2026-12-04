← [Tankie](../../README.md) · [Docs index](../../docs/README.md)

# Manual / hardware-only tests

This directory is the home for **manual acceptance tests** that can only run on
dedicated hardware — the kind of checks that need the real tank (ESP8266 +
motor H-bridge + camera Pi) and/or a specific network state, so they are run by
a human on the box rather than in CI. They are **not** part of the automated
host suite (`tests/run_tests.sh`), which is what CI runs.

> **First run after a fresh install?** Start with the
> [full setup checklist](full_setup_checklist.md). It goes in order, from the
> ESP flash to an end-to-end test of the design, and each step says what to expect.

| Test | What it needs | What it does |
|------|---------------|--------------|
| `full_setup_checklist.md` | A new or wiped setup: the ESP, the Pi, LocalAI for the AI steps | **Manual checklist** from the ESP flash through the Pi install, the UI, the control modes, AI mode, OTA and latency. Run it in order and tick each step as you go. |
| `flash_ota_test.sh` | The tank Pi + the ESP8266 (D1 Mini) on its `tankie-esp` fallback AP, serial console on `/dev/ttyUSB0` | One-command OTA acceptance test: confirms the AP is visible, joins the `tankie-esp` AP, captures the ESP console, verifies the web/OTA endpoints before **and** after, runs `raspberry_pi/flash_ota.sh` (firmware + data partition), then **always** restores the infrastructure WiFi. Run with `bash tests/manual/flash_ota_test.sh`. |
| `run_manual.py` + `specs/` | The tank Pi, tank powered + on a clear surface, bridge daemon running | **Systematic low→high integration test harness** (issue #87): walks the test plan, shows the expected hardware behaviour, sends the action through the right layer, auto-checks machine-verifiable evidence, and asks PASS/FAIL/SKIP + a comment. See below. |

---

## The manual integration test harness (issue #87)

A **human-in-the-loop** harness that walks a low→high integration test plan on
the real tank — from raw serial firmware commands up to the AI instructing the
tank. For each test it prints the **expected behaviour**, sends the action
through the right **layer adapter**, **auto-checks** the machine-verifiable
evidence, and prompts the operator for **PASS / FAIL / SKIP + a comment**. It
writes a JSONL + self-contained dark-theme HTML report.

### Layout

```
tests/manual/
  run_manual.py        # the runner (stdlib + PyYAML; the stable entry point)
  brain_manual_harness.py  # offline Phase 2 brain harness (S6-07…S6-16, no hardware)
  requirements.txt     # operator deps (PyYAML + pyserial; per-layer extras noted)
  specs/               # declarative test specs — the STABLE CONTRACT
    power.yaml         #   Stage 0 — power & boot
    serial.yaml        #   Stage 1 — raw serial (firmware protocol)
    bridge.yaml        #   Stage 2 — bridge daemon (socket + state store)
    camera.yaml        #   Stage 4 — mediamtx streaming
    ai.yaml            #   Stage 5 — LocalAI + legacy ai_control.py
    brain.yaml         #   Stage 6 — AI brain: reflex (T4) + deliberation (T5) + orchestrator (T6)
    soak.yaml          #   Stage 7 — cross-cutting / soak / safety
  adapters/            # thin layer adapters (one per signal stage)
    base.py            #   shared core: evidence shape + assertion engine (pure)
    bridge.py  raw_serial.py  camera.py  localai.py  ai_control.py  brain.py
  results/             # generated reports (git-ignored)
```

### Quick start (on the tank Pi)

```bash
pip3 install -r tests/manual/requirements.txt          # PyYAML + pyserial
# per-layer extras (only for the layers you will use):
#   camera RTSP probe : apt install ffmpeg
#   brain (Stage 6)   : pip3 install -r raspberry_pi/brain/requirements.txt
#   ai_control (5)    : pip3 install -r ai-control/LocalAI/requirements.txt

python3 tests/manual/run_manual.py --dry-run           # validate, no hardware
python3 tests/manual/brain_manual_harness.py           # Phase 2 brain wiring, offline (no tank)
python3 tests/manual/run_manual.py --suite all \
    --i-confirm-tank-is-clear                          # the full low→high run
python3 tests/manual/run_manual.py --suite bridge --filter S2-03   # one test
```

The report lands in `tests/manual/results/manual-<timestamp>.{jsonl,html}`.

### The spec format (the stable contract)

Each test case is a small YAML mapping. This is the **contract a future web UI
will consume** — the runner is transport-agnostic and stateless per-test, so a
web front-end is a thin client over the same spec (the issue's "design for
that"):

```yaml
- id: S2-03
  layer: bridge                # which signal stage (selects the adapter)
  title: "auto_profile clamp: AI speed limit (issue #31, #192)"
  safety: med                  # low | med | high (gates --max-safety)
  setup:    [{cmd: stop}]      # optional best-effort pre-steps
  action:   {cmd: drive, speed: 200, steer: 0, settle_s: 2, src: ai}  # src picks the source class (default cli = human, see "Bridge modes")
  observe:
    expected: "Tests the AI speed limit: a speed of 200 from src ai is clamped to the auto_profile max_speed (40)…"
    auto:                            # machine-checkable assertions (optional)
      - path: reply.clamped.speed
        eq: 40
  teardown: [{cmd: stop}]      # optional best-effort post-steps
```

Assertion operators: `eq`, `ne`, `gt`, `lt`, `gte`, `lte`, `contains`, and
`exists: true|false`. Paths are dotted (e.g. `state.last_state.speed`). A
missing path is a **failure** — a test that cannot find the evidence it asserts
on is not passing.

### Bridge modes for manual tests (issue #193)

The bridge only lets the CLI source (`src: cli`, the default for these
actions) drive when **maintenance mode is on** and the matching mode is
**human**. The AI-source tests need **drive mode `ai`** (and camera mode `ai`
where they move the camera). Without this setup the bridge replies
`{"ok": false, "code": "mode", ...}` and the test fails on its `reply.ok`
check; that is the gate working, not a bridge fault.

| Specs | Source | Needs |
|-------|--------|-------|
| bridge S2-01, S2-02, S2-05 to S2-09, soak S7-03 setup `stop` | `cli` | maintenance on; drive and camera mode human |
| bridge S2-03, S2-04, S2-10, soak S7-03 | `ai` | drive mode `ai` (setup switches it with `control`, src ui) |
| ai_control S5-04 to S5-07, soak S7-05 (drive/camera instructions) | `ai` | drive and camera mode `ai`, set by setup steps with `layer: bridge` |
| brain S6-17 (`fakes: false`, the live brain) | `brain` | drive and camera mode `ai`, same setup |

The AI-source specs set these modes in `setup` and end with a **kill switch**
teardown (`{layer: bridge, cmd: stop, src: ui}`), which stops the tank and puts
drive mode back to human. Specs with `fakes: true` (brain) use a fake bridge
and need no setup. A stop with maintenance on, from `cli`, is also the kill
switch in ai mode. Human drives are stopped by
the bridge 500 ms after the last refresh, so a single `cli` drive only moves
briefly (S2-02).

The Pi UI's Control tab (#198) can do the same setup: its **Maintenance** toggle
turns maintenance mode on or off, and the Drive/Camera switches set the modes
(all sent with `src: ui`). The manual CLI tests can use it instead of the bridge
config. Switch drive to Human in the UI, then turn maintenance on. Maintenance
mode is kept in the running bridge only: a bridge restart goes back to the
config values below.

To set it in the bridge config instead, set this up and restart the bridge:

```yaml
# /etc/tankie/serial_bridge.yaml (on the tank Pi)
maintenance_start: true          # the CLI counts as a human source
control_start:
  drive: human                   # AI tests switch this to ai themselves
  camera: human
```

```bash
sudo systemctl restart tankie-serial     # the bridge daemon
```

Turn maintenance off in the UI, or set `maintenance_start` back to `false` (and
restart), when the manual run is done, so the CLI gate is closed again. The bridge log (`journalctl -u
tankie-serial`) shows each rejected command as `rejected: ...`.

### Safety

* Setup and teardown steps go to the case's layer adapter. A step can name
  its own layer with `layer:`, e.g. `{layer: bridge, cmd: control, drive: ai,
  src: ui}` under a brain or ai_control case.
* The Ctrl-C emergency stop sends `{"cmd": "stop", "src": "ui"}` to the bridge
  and prints the reply. It is accepted in both modes, and in ai mode it is the
  kill switch. If the bridge does not confirm it, the run prints
  `EMERGENCY STOP NOT CONFIRMED`: stop the tank by hand.

* `--i-confirm-tank-is-clear` is **required** before any motion test (safety
  `med`/`high`) runs.
* `--max-safety low|med|high` caps the safety levels that will run.
* `Ctrl-C` sends `stop` to the tank immediately.
* Motion tests carry a `teardown: [{cmd: stop}]` so the tank always ends stopped.

### Design-for-web (issue #87 "a web based interface … for a later step")

The runner is transport-agnostic and stateless per-test, and **the YAML spec is
the stable contract**. A later web UI is a thin client over the same spec + a
tiny `run_manual.py --serve` HTTP form — no rework of the tests. Nothing here
requires a web stack to run today.

### No CI job (issue #87 Q7)

Per the issue's decision, this is a **hardware acceptance tool**, not a CI job.
The code is kept `py_compile`-clean and `--dry-run` validates the specs +
dependencies anywhere (safe on a build box) without touching the tank/network.
