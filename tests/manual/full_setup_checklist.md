← [Tankie](../../README.md) · [Docs index](../../docs/README.md) · [Manual tests](README.md)

# Full setup from scratch: manual checklist

Run this on a new or wiped setup, from the ESP flash to the end-to-end test of
the design. It is the recommended first run after a fresh install. The steps
are in order, and later steps assume the earlier ones passed.

- Tick each box with `[x]` as you go. If a step fails, fix it before you move on.
- `Expected` is what you should see. `If it fails` gives the first place to look.
- Commands run on the Pi unless a step says otherwise. Run them from the repo
  checkout, the one that contains `raspberry_pi/` and `tests/`.
- Sections 6 to 8 move the tank. Keep it on a clear surface, and be ready to
  press STOP.

---

## 1. Before you start

- [ ] **ESP8266 (D1 Mini) wired to the Pi.** The control link is the Pi's UART
  (`serial_port: /dev/ttyS0` in `raspberry_pi/conf/serial_bridge.yaml`). The
  first flash goes through the CH340 USB adapter on the Pi.
  ```bash
  ls -l /dev/ttyS0
  ls -l /dev/ttyUSB0          # only needed for the first USB flash (section 2)
  ```
  Expected: `/dev/ttyS0` exists. `/dev/ttyUSB0` exists only while the CH340 is plugged in.
  If it fails: check the wiring in [hardware](../../docs/hardware.md) and the USB cable.
- [ ] **Camera Module 3 on the CSI port.** `setup.sh` enables the camera. If you
  enabled it for the first time, reboot once.
  ```bash
  ls -l /dev/video0
  ```
  Expected: `/dev/video0` exists after the reboot.
  If it fails: reboot once more, and check the camera ribbon cable.
- [ ] **Raspberry Pi OS (64-bit), on the local Wi-Fi.** The Pi has an IP on
  `wlan0`, and you can reach it over SSH. Note its address as `<pi>`.
  ```bash
  ip -4 addr show wlan0
  ```
  Expected: an `inet` address on `wlan0`.
  If it fails: see the [WiFi watchdog](../../raspberry_pi/README.md#wifi-watchdog) section.
- [ ] **LocalAI reachable (for section 7).** The brain reads the URL from
  `localai_base_url` in `/etc/tankie/brain.yaml`. Run this check after section 3, when the file exists.
  ```bash
  grep '^localai_base_url' /etc/tankie/brain.yaml     # note the value
  curl -fsS --max-time 3 <localai_base_url>/models    # replace with the value above
  ```
  Expected: a JSON list of models.
  If it fails: fix `localai_base_url`, then `sudo systemctl restart tankie-brain`.
- [ ] **Docs at hand:** [hardware and wiring](../../docs/hardware.md),
  [Pi software](../../raspberry_pi/README.md), [build](../../docs/build.md),
  [firmware and OTA](../../docs/ota.md), [serial protocol](../../docs/serial-protocol.md).

## 2. Flash the ESP firmware

Run this before section 3. If `setup.sh` has not run yet, install the ESP
toolchain first (see the prerequisites in
[raspberry_pi/README.md](../../raspberry_pi/README.md#flashing-the-esp8266-d1-mini-from-the-pi)):
`arduino-cli core install esp8266:esp8266` and `pip3 install --user pyserial`.

- [ ] **Build the firmware and the data partition.**
  ```bash
  bash raspberry_pi/build.sh
  ls -l /tmp/tankie-flash/tankie.ino.bin /tmp/tankie-flash/tankie.ino.data.bin
  ```
  Expected: both files exist. The build output is `/tmp/tankie-flash` by default,
  and `/var/lib/tankie/flash` after section 3 if `/etc/tankie/flash.env` sets it.
  If it fails: check that `arduino-cli` is on `PATH` and the esp8266 core is installed.
- [ ] **Check the OTA login defaults.** Default login `Tankie` / `Tankie`.
  ```bash
  grep -n '^OTA_USER\|^OTA_PASS' raspberry_pi/conf/flash.conf
  ```
  On the tank, the installed helpers read `/etc/tankie/flash.conf` instead (check it with
  `grep -n '^OTA_USER\|^OTA_PASS' /etc/tankie/flash.conf`).
  Expected: `OTA_USER="${OTA_USER:-Tankie}"` and `OTA_PASS="${OTA_PASS:-Tankie}"`.
  Change both in section 10. Do not put a new password in the repo file.
  If it fails: the file differs from `main`. Check the branch you have checked out.
- [ ] **First flash over USB.** Plug the D1 Mini in through the CH340. Use the
  Pi's USB port and the good cable (see the cable note in
  [raspberry_pi/README.md](../../raspberry_pi/README.md#flashing-the-esp8266-d1-mini-from-the-pi)).
  ```bash
  bash raspberry_pi/flash_serial.sh
  ```
  Expected: esptool prints `Hash of data verified`, then
  `OK: flash verified — new firmware is up (hello / console active)`.
  If it fails: `failed to send control message` means the cable (swap it). `Timed out
  waiting for packet header` is the same. `no firmware console output` means check the ESP's power.
- [ ] **The hello line reports protocol 2.** The firmware prints one JSON line on boot:
  ```
  {"type":"hello","proto":2,"fw":"v0.1-serial"}
  ```
  Expected: `"proto":2`. The bridge checks this in section 4.
  If it fails: the flash check did not see the hello. Check the ESP's power and the console, then flash again.
- [ ] **Later re-flashes go over WiFi.** `flash_ota.sh` needs the ESP reachable at
  `OTA_URL` (the `tankie-esp` AP at `192.168.4.1`, or the ESP's address on your WiFi). It
  is used in section 10. Do not run it here.

## 3. Install the Pi software

- [ ] **Run the installer from the checkout.** The ESP sketch path comes from
  the checkout that runs `setup.sh`, so run it from there. Add `--reset-config`
  only when you want the serial and brain configs replaced. Each old file is kept next to it as
  `<name>.bak.<random>`, and the new file is written in its place.
  ```bash
  cd raspberry_pi
  sudo bash setup.sh                     # keeps existing configs
  # sudo bash setup.sh --reset-config    # also replaces serial_bridge.yaml and brain.yaml
  ```
  Expected: the output ends with `Done.`. The verify lines say `Service 'mediamtx.service' is active.`,
  `WiFi watchdog timer is active`, `Serial bridge installed:` and `AI brain installed:`.
  If it fails: follow the `check:` hint the script prints, or run `journalctl -u <unit> -n 50`.
- [ ] **The helpers are on `PATH`.** The installer installs the ESP helpers and the CLIs.
  ```bash
  command -v tankie-build tankie-flash tankie-flash-ota tankie-flash-ota-test tankie-serial tankie-ui
  sudo cat /etc/tankie/flash.env
  ```
  Expected: six paths under `/usr/local/bin`. `flash.env` has `TANKIE_SKETCH_DIR=<checkout>/tankie`.
  If it fails: re-run `sudo bash setup.sh` from the checkout.
- [ ] **The services are running.**
  ```bash
  systemctl is-active mediamtx tankie-serial tankie-brain tankie-ui wlan0-watchdog.timer
  ```
  Expected: five lines, all `active`. `tankie-brain` starts only if LocalAI answered
  during setup. Otherwise run `sudo systemctl start tankie-brain` after section 1.
  If it fails: `journalctl -u <unit> -n 50`.
- [ ] **The static install check passes (optional, on the checkout).**
  ```bash
  bash tests/pi_install_check.sh
  ```
  Expected: `all checks passed` and exit code 0. This is a static check of the
  files. It does not start anything.
  If it fails: the message names the file to fix.
- [ ] **The config file permissions.**
  ```bash
  stat -c '%a %U:%G %n' /etc/tankie /etc/tankie/brain.yaml /etc/tankie/serial_bridge.yaml /etc/tankie/ui.yaml /etc/tankie/mediamtx.yml /etc/tankie/flash.env
  ```
  Expected: `/etc/tankie` is `1775 root:pi`. `brain.yaml` and `serial_bridge.yaml` are `644 pi:pi`.
  `ui.yaml` is `600 pi:pi`. `mediamtx.yml` and `flash.env` stay `root`.
  If it fails: re-run `sudo bash setup.sh`. Re-runs fix the owners and modes.
- [ ] **`flash.env` is a root-owned regular file.** The flash scripts read it as shell code, so they
  ignore it when it is a symlink, not owned by root, or group- or world-writable.
  ```bash
  stat -c '%a %U:%G %F' /etc/tankie/flash.env
  ```
  Expected: `600 root:root regular file` (`OTA_PASS` may be in it, so only root reads it).
  If it fails: a flash script prints `warning: ignoring /etc/tankie/flash.env: ...`. Fix it with
  `sudo chown root:root /etc/tankie/flash.env && sudo chmod 0600 /etc/tankie/flash.env`, or re-run `setup.sh`
  (it removes a symlink, and stops with a message for other odd files).

## 4. Bridge sanity

- [ ] **The bridge state with the stock config.**
  ```bash
  tankie-serial state
  ```
  Expected: `"link_up": true`, `"proto": 2`, `"proto_ok": true`,
  `"control": {"drive": "human", "camera": "human"}`, `"maintenance": false`.
  The `control` values come from `control_start`. The defaults are human and human.
  If it fails: `link_up: false` means the ESP link is down. Check the wiring
  and `journalctl -u tankie-serial -n 100`. `proto_ok: null` or `false` means the hello did not arrive or
  it reports a different protocol. Re-flash the firmware (section 2).
- [ ] **The state file is the same data.**
  ```bash
  sudo cat /var/lib/tankie/state.json
  ```
  Expected: the same keys as above, with `updated_at` set.
  If it fails: check that `state_file` in `serial_bridge.yaml` is `/var/lib/tankie/state.json`.
- [ ] **The bridge logs the hello and the modes.**
  ```bash
  journalctl -u tankie-serial | grep -E 'hello: proto|control: drive'
  ```
  Expected: `hello: proto=2 fw=v0.1-serial` and `control: drive=human camera=human maintenance=False`.
  If it fails: `journalctl -u tankie-serial -n 200`.
- [ ] **The systemd watchdog is quiet.** The bridge pings systemd. If it stops,
  systemd restarts the bridge.
  ```bash
  journalctl -u tankie-serial | grep -i 'watchdog'
  ```
  Expected: no `Watchdog timeout (limit 5s)!` line on a normal run. A line like that
  means systemd restarted the bridge after 5 s without a ping. Look at the lines just before it.
  If it fails: see the [serial bridge service](../../raspberry_pi/README.md#serial-bridge-service-issue-194) section.
- [ ] **(optional) The protocol check recovers after a bridge restart.** The bridge asks
  the ESP for its hello again on start, so no ESP reboot is needed.
  ```bash
  sudo systemctl restart tankie-serial
  tankie-serial state          # wait about 3 s after the restart, then run it
  ```
  Expected: `"proto_ok": true` again, and no ESP reboot. The motors stop during the
  restart, as designed.
  If it fails: `journalctl -u tankie-serial | grep 'no hello'`. The bridge logs that
  line when the ESP did not answer the first request.

## 5. Pi UI login

- [ ] **The UI loads.** Open `http://<pi>:8090/` in a browser on your LAN.
  Expected: a login prompt, then the **Control** tab with **Config** next to it.
  If it fails: `systemctl status tankie-ui` and `journalctl -u tankie-ui -n 50`.
- [ ] **The default login is in use.** Log in as `Tankie` / `Tankie`.
  ```bash
  journalctl -u tankie-ui | grep -i 'default login'
  ```
  Expected: the warning `UI is using the default login (Tankie/Tankie)`.
  If it fails: the password may already be changed. Use the new one.
- [ ] **The API answers with login.**
  ```bash
  curl -s -o /dev/null -w '%{http_code}\n' http://<pi>:8090/api/state
  curl -s -u Tankie:Tankie http://<pi>:8090/api/state
  ```
  Expected: `401` without login. With login, a JSON object with the bridge state.
  If it fails: the `401` on the second command means the password is not `Tankie`.
- [ ] **Change the password (CLI).** Prompts twice, then a restart.
  ```bash
  sudo tankie-ui set-password
  sudo systemctl restart tankie-ui
  ```
  Expected: `password updated in /etc/tankie/ui.yaml; restart the UI to apply`. The old login
  fails and the new one works. Passwords must be 8 to 256 characters. YAML comments in
  `ui.yaml` are lost on the write.
  If it fails: a short password gives `password must be at least 8 characters`.
- [ ] **Change the password (config tab).** Config tab → **UI** → **Login**: enter **Current password**
  and **New password** (8 to 256 characters), and **Repeat new password**, then **Save UI**.
  Expected: no restart. The message reads `saved; the new login applies now. Log in again with the new credentials.`
  The browser's open control connections are closed, so log in again.
  If it fails: a wrong current password shows `wrong password`. A validation error sits next to its field, and nothing is written.

## 6. Control tab, human driving

Start with drive and camera in **Human** and maintenance **off**. These are the defaults.

- [ ] **The video shows.** Open the Control tab and wait for the image.
  ```bash
  curl -s http://127.0.0.1:9997/v3/paths/list     # on the Pi; lists the cam path
  ```
  Expected: a live picture within a few seconds. The camera runs only while a client is connected.
  If it fails: `journalctl -u mediamtx -n 50`. The video is `http://<pi>:8889/cam/`.
- [ ] **Become the driver.** Move the joystick. The first browser to move it while
  nobody drives becomes the driver. You can also click **Modes › Drive › Human** first,
  when drive is in AI.
  Expected: **Drive role** reads `driver (this browser)`.
  If it fails: the message line says why (`not_driver` means another browser holds the role).
- [ ] **Joystick drive.** Move the stick forward slowly, then steer.
  Expected: the tank moves and the readout shows the values.
  If it fails: `journalctl -u tankie-ui -n 50`, and `tankie-serial state` for the link.
- [ ] **Joystick on a phone.** Load `http://<pi>:8090/` on a phone and drag the stick.
  Expected: the same as with the mouse.
- [ ] **Release stops the tank.** Let go of the stick.
  Expected: the readout returns to `speed 0 · steer 0` and the tank stops.
  If it fails: the stop is sent once on release. Check the UI log.
- [ ] **STOP button.** Drive, then press **STOP** in the bottom bar.
  Expected: the tank stops. Drive stays Human. The stick must return to neutral before
  the tank moves again, so a stick held forward does not restart it.
  If it fails: cut the motor power at once, then check `journalctl -u tankie-ui -n 50`.
- [ ] **A second browser is watching.** Open the page in a second browser or a private window.
  Expected: its drive banner reads `Watching: another browser is driving. Take over to drive.`
  and it shows **Take over drive**. Press it. The second browser becomes the driver and the
  first one is watching. The tank stops first.
  If it fails: check that both browsers reach the same UI.
- [ ] **Camera in Human, pan and tilt.** Move the **Pan** and **Tilt** sliders, then **Center**.
  Expected: the camera moves. **Camera role** reads `operator (this browser)`.
  If it fails: check that camera mode is Human. `tankie-serial state` shows `control.camera`.
- [ ] **A separate camera operator.** With browser A driving, press **Take over camera** in browser B.
  Expected: B moves the camera. A still drives. The two roles show separately, in
  **Drive role** and **Camera role**.
  If it fails: browser A should show `camera: watching` in its camera banner.
- [ ] **Closing the driving tab stops the tank and keeps drive Human.** Close browser A while it drives.
  Expected: the tank stops within about a second. Drive stays Human, so AI is locked out.
  Browser B shows `Driver lost: the tank was stopped. Take over to drive.`
  ```bash
  grep on_driver_disconnect /etc/tankie/ui.yaml     # expected: stay_human
  journalctl -u tankie-ui | grep 'stop sent after the driver was lost'
  ```
  If it fails: check `on_driver_disconnect` in `/etc/tankie/ui.yaml`, and the UI log.
- [ ] **The status panel shows the brain's live state (#210).** Control tab, with `tankie-brain` running.
  Expected: **Brain** says `running (updated N s ago)`, and **Pending action** and **Last VLM decision**
  show the brain's current task and decision (or `–` when there is none yet).
  Then stop the brain and watch the panel:
  ```bash
  sudo systemctl stop tankie-brain
  ```
  Expected: within a few seconds **Brain** says `brain not running` (for example `brain not running (state file is old)`).
  Start it again with `sudo systemctl start tankie-brain`; the panel goes back to `running`.
  If it fails: check `journalctl -u tankie-brain -n 50`, and that `brain_state_file` in `/etc/tankie/brain.yaml`
  matches the one the UI reads (`/etc/tankie/ui.yaml`).
- [ ] **Lost network while driving does not drive the tank away.** Hold the stick forward,
  then turn off the browser's Wi-Fi (for example a phone's Wi-Fi). Wait 5 s, then turn it back on.
  Expected: the tank stops when the heartbeat is lost. After you reconnect it does
  **not** move on its own. The banner says `Driver lost` and asks you to take over.
  If it fails: this is a safety bug. Press **STOP** at once and check the UI log.
- [ ] **Bridge outage, stick released: no motion after recovery.** Drive forward, then
  **release the stick**. Only then run this on the Pi:
  ```bash
  sudo systemctl kill -s SIGKILL tankie-serial
  ```
  Expected: the tank is stopped. systemd restarts the bridge (`Restart=always`). The tank does
  not move when the bridge is back, and it moves again only when you move the stick.
  If it fails: press **STOP**, then check `journalctl -u tankie-serial -n 100`. This case must hold.
- [ ] **Bridge outage, stick held: driving resumes.** Drive forward, keep the stick held, and run
  the same `kill` command.
  Expected: the tank stops during the outage (the ESP's 1 s serial watchdog). When the bridge is back,
  the tank drives again while the stick is still held. You stay the driver through the outage, and
  this is expected: the stick sends fresh input. Release the stick to stop.

## 7. AI mode

Needs LocalAI (section 1) and `tankie-brain` active (section 3).

- [ ] **Switch drive to AI.** Click **Modes › Drive › AI**.
  Expected: the Drive mode shows AI, the tank stops, and
  `tankie-serial state` shows `"control": {"drive": "ai", ...}`.
  If it fails: the mode change needs the UI. The CLI cannot switch modes.
- [ ] **(optional) Switch camera to AI.** Click **Modes › Camera › AI**.
  Expected: the brain may move the camera. Skip this if you only want the drive test.
- [ ] **Enter a task.** Type a short task, for example `drive forward slowly`, then **Send**.
  Expected: the **Brain task** status shows the task. The file holds it:
  `sudo cat /var/lib/tankie/task.json`.
  If it fails: the box says `the brain package is not installed` when the brain is missing. Run `sudo bash setup.sh` again.
- [ ] **The brain drives.** Follow the brain log:
  ```bash
  journalctl -u tankie-brain -f
  ```
  Expected: `brain starting (vlm=... reflex_hz=10 deliberate_hz=1 ...)` near the start. Then
  `deliberate: VLM says: ...` lines, and the tank moves at no more than the `auto_profile` limit (40).
  The motion comes in **pulses**: after each VLM decision the tank drives for at most
  `pending_drive_ttl_s` (2 s), then idles until the next decision (a VLM call takes several seconds).
  This is intended: it never drives on a stale decision.
  If it fails: no `VLM says` lines. Grep the log for `VLM call failed`, then check LocalAI in section 1.
- [ ] **(optional) Tune the AI timing.** If the pulses feel too short, raise **Brain › pending_drive_ttl_s**
  in the Config tab and restart `tankie-brain`. If the brain often skips decisions, check
  `liveness.frame_frozen_s` in `brain_cli state` while driving: if it often exceeds 2.5 s, raise
  `deliberate_max_frame_age_s` (keep it below `grab_stale_after_s`, 3.0). Dropped late decisions show as
  `decision too old (N s)` under **Last VLM decision**.
- [ ] **Camera dropout stops the AI.** While the brain drives, stop the camera: `sudo systemctl stop mediamtx`.
  Expected: the tank stops within a few seconds and does **not** resume the old drive when you start
  mediamtx again (`sudo systemctl start mediamtx`). It drives again only after a fresh VLM decision.
- [ ] **STOP is the kill switch.** Press **STOP** while the brain drives.
  Expected: the tank stops, **Modes › Drive** switches to Human, and the task is cancelled
  (the default `human_mode_task: cancel`). The brain logs `brain: drive switched to human; task cancelled`.
  ```bash
  journalctl -u tankie-brain -n 30 | grep 'switched to human'
  ```
  If it fails: STOP again. Then `tankie-serial state` shows the real drive mode.
- [ ] **Camera in Human while drive is AI.** Set **Modes › Camera › Human**, then set drive to AI and start a task.
  Expected: the brain drives, but it does not move the camera. Pan and tilt stay where you put them.
  If it fails: check `control.camera` in `tankie-serial state`.

## 8. Maintenance mode and CLI

The CLI (`tankie-serial`) counts as a human source only while maintenance is on.

- [ ] **The CLI is refused while maintenance is off.** Drive mode Human, maintenance off.
  ```bash
  tankie-serial drive --speed 20 --steer 0
  ```
  Expected: JSON with `"ok": false` and `"code": "mode"`. The error says maintenance mode is off.
  If it fails: the CLI should never move the tank here. Press STOP and check `maintenance` in `tankie-serial state`.
- [ ] **Turn maintenance on.** Tick **Maintenance mode (CLI may drive)** in the UI.
  ```bash
  tankie-serial state | grep maintenance     # expected: "maintenance": true
  ```
  Expected: `"maintenance": true`.
  If it fails: the checkbox stays greyed out until the page connects. Reload the page.
- [ ] **A short CLI drive works in Human mode.**
  ```bash
  tankie-serial drive --speed 30 --steer 0
  tankie-serial stop
  ```
  Expected: `"ok": true` for both. The tank moves for about half a second, unless you send more drives.
  A human drive stops by itself after `command_timeout_ms_human` (500 ms).
  If it fails: `"code": "mode"` means maintenance or drive mode is not set. Check `tankie-serial state`.
- [ ] **A CLI stop in AI mode is the kill switch.** Switch drive to AI in the UI, keep maintenance on, then:
  ```bash
  tankie-serial stop
  ```
  Expected: `"ok": true`. The UI shows drive back in Human, and the task is cancelled.
  If it fails: the CLI stop is only a kill switch with maintenance on. Turn it on, then retry.
- [ ] **A CLI drive is refused in AI mode.** Drive mode AI, then:
  ```bash
  tankie-serial drive --speed 10 --steer 0
  ```
  Expected: `"ok": false` and `"code": "mode"`. Only the brain or AI sources drive in AI mode.
- [ ] **The manual test harness needs maintenance on and the right modes.** Read
  [Bridge modes for manual tests](README.md#bridge-modes-for-manual-tests-issue-193)
  first: it is the table of modes each spec needs. Check the specs without hardware:
  ```bash
  python3 tests/manual/run_manual.py --dry-run --suite all
  ```
  Expected: `OK — specs are valid and the runner is importable. No tank/network was touched.`
- [ ] **Turn maintenance off when done.** Untick the checkbox.
  Expected: `"maintenance": false` in `tankie-serial state`.

## 9. Config tab

Saved **Brain** and **Bridge** values take effect after the service restarts. The **UI** group applies at once.

- [ ] **A brain setting, after a restart.** Config tab → **Brain** → change **Reflex loop (Hz, 1–50)** → **Save brain**.
  Expected: the message `saved; restart tankie-brain to apply (sudo systemctl restart tankie-brain)`.
  Then:
  ```bash
  sudo systemctl restart tankie-brain
  grep '^reflex_hz' /etc/tankie/brain.yaml
  journalctl -u tankie-brain | grep 'brain starting' | tail -1
  ```
  Expected: the new value is in the file and in the `brain starting` line.
  If it fails: a bad value shows an error next to the field and nothing is written.
- [ ] **Recording fields (#196).** Config tab → **Brain** → **Human-drive recording (#196)**: the checkbox
  **Record human driving**, **Sample rate (Hz, 0.01–10)**, **Stop recording at (MB, 1–1000000)** and
  **Pause while free space is below (MB, 0–1000000)**. Enter `0` for the sample rate, then **Save brain**.
  Expected: the field shows an error and nothing is saved. Then set a valid value (for example `2`) and save.
  The status panel's **Recording** line shows `off` while recording is disabled.
  If it fails: check `record_human_hz` and the other `record_human_*` keys in `/etc/tankie/brain.yaml`.
- [ ] **A bridge speed limit is clamped.** Config tab → **Bridge** → under **Human drive limits**
  tick **Limit human drive**, set its **Max speed** to `20`, **Save bridge**. The message reads
  `saved; restart tankie-serial to apply (sudo systemctl restart tankie-serial)`. Then:
  ```bash
  sudo systemctl restart tankie-serial
  tankie-serial drive --speed 100 --steer 0       # maintenance on, drive Human
  tankie-serial stop
  ```
  Expected: the reply has a `clamped` value of `{"speed": 20, ...}`. Undo the limit afterwards.
  The AI limit (`auto_profile`) is checked by manual spec S2-03, which needs drive in AI mode:
  `python3 tests/manual/run_manual.py --suite bridge --filter S2-03`.
  If it fails: the reply has no `clamped` key. Check `human_profile` in `/etc/tankie/serial_bridge.yaml`.
- [ ] **Wi-Fi from the ESP card (part 2 of #199).** Config tab → **ESP** → **Wi-Fi** shows
  `Current Wi-Fi: <ssid>, mode <sta|ap>, IP <ip>.` Check the same values on the Pi:
  ```bash
  tankie-serial wifi                    # "ok": true, "ssid", "mode", "ip"; no password
  ```
  Expected: the card and the CLI agree. The reply has no `pass` key.
  If it fails: `Current Wi-Fi: unavailable (no wifi reply from ESP …)` means the ESP did not answer in time:
  check `journalctl -u tankie-serial -n 50` and that the ESP is connected.
- [ ] **Save a Wi-Fi config from the ESP card.** Enter the **same** SSID and password as now, **Save Wi-Fi
  and reboot ESP**, then **OK** in the dialog.
  Expected: the page says `Wi-Fi saved. The ESP reboots now to apply it …`, the password fields clear, and
  after about 10 s the **Current Wi-Fi** line shows the same ssid again. The tank drives when the ESP is back.
  If it fails: a field error (for example `must be empty or 8-63 bytes`) means nothing was sent. A `[range]`
  or `[overflow]` tag means the ESP refused the value. A `[timeout]` tag means no ack: run `tankie-serial wifi`
  to see whether the config was stored. A wrong config makes the ESP start its setup AP `tankie-esp`:
  set Wi-Fi again from this card (the serial link still works).
- [ ] **Reset Wi-Fi from the ESP card (then set it again).** **Reset Wi-Fi**, then **OK**.
  Expected: `Wi-Fi reset. The ESP reboots now …`. After the reboot the ESP has no Wi-Fi and starts its
  setup AP `tankie-esp`. Set Wi-Fi again from the card (or with `tankie-serial wifi --ssid <name> --pass-stdin`)
  and check that **Current Wi-Fi** shows the network again.
  If it fails: check `journalctl -u tankie-serial -n 50`.
- [ ] **The ESP card refuses bad input.** Enter an SSID with a tab, or a 5-character password, then save.
  Expected: a field error, and no request reaches the ESP (the bridge log shows no `set_wifi`).
  If it fails: this is a bug in the UI validation; check the browser's network tab.
- [ ] **The human command timeout is range-checked.** Config tab → **Bridge** → **Human command timeout (ms, 400–2000)**:
  enter `100`, then **Save bridge**.
  Expected: the field shows an error, and nothing is saved (`/etc/tankie/serial_bridge.yaml` is unchanged).
- [ ] **`on_driver_disconnect` applies at once.** Config tab → **UI** → **When the driver's browser goes away** →
  **Stop, then hand drive to the AI** → **Save UI**. No restart.
  Expected: when the driving browser closes, the tank stops and drive switches to AI.
  Put it back to **Stop and stay in human mode** afterwards.
  If it fails: check `on_driver_disconnect` in `/etc/tankie/ui.yaml` and `journalctl -u tankie-ui`.

## 10. ESP and OTA

- [ ] **Set a new OTA login (maintenance on).** Replace `<name>` with your user name.
  ```bash
  tankie-serial ota-auth --user <name>
  ```
  Expected: a password prompt with no echo, then `"ok": true`. The new login applies at once, with no reboot.
  Rules: the user is 1 to 32 printable ASCII characters with no `:`. The password is 4 to 64
  printable ASCII characters. The password is never a command-line argument.
  If it fails: `"code": "mode"` means maintenance is off. A reply with an error means one of the rules above is broken.
- [ ] **Set the OTA login from the ESP card.** Config tab → **ESP** → **OTA password (for flash_ota.sh)**:
  the user, the new password, and the password again. **Save OTA login**.
  Expected: `OTA login saved on the ESP. Update OTA_USER and OTA_PASS …`, and the password fields clear.
  Then run `tankie-serial ota-auth` only if you did not use the card. The login applies at once.
  If it fails: a field error names the rule (no `:` in the user, printable ASCII only, password 4–64).
  A `[mode]` tag means the bridge refused the request (the UI is not allowed for this source).
- [ ] **Set the new login for the flash scripts.** `flash_ota.sh` takes the login from one of these:
  - `OTA_USER` and `OTA_PASS` in `raspberry_pi/conf/flash.conf`, in your checkout (do not commit this file),
    or in `/etc/tankie/flash.conf` for the installed helpers (`0644`: no password there, use `flash.env`).
    A checkout's `conf/flash.conf` wins over `/etc/tankie/flash.conf`.
  - Or, for one run, in the environment: `OTA_USER=<name> OTA_PASS=<password> bash raspberry_pi/flash_ota.sh`.
    This keeps the password out of any file.

  Using `/etc/tankie/flash.env` also works. `setup.sh` writes it `root:root` mode `0600`, so only root can read
  it. Check it, then edit it with `sudo`:
  ```bash
  stat -c '%a %U:%G' /etc/tankie/flash.env          # expected: 600 root:root
  ```
  A flash script run as root reads it. A script run as another user (for example `pi`) prints
  `warning: not reading /etc/tankie/flash.env` and takes the login from `flash.conf` or the environment.
  Expected: the flash script uses the new values, and no `warning: ignoring` line appears.
- [ ] **OTA flash works with the new login.** Use the ESP's address: its DHCP lease on
  your router, or `192.168.4.1` if the ESP is on the `tankie-esp` AP. `tankie-serial wifi`
  prints the ESP's address (`ip`) and mode (`sta` or `ap`) in its reply.
  ```bash
  OTA_URL=http://<esp-ip>/update bash raspberry_pi/flash_ota.sh
  ```
  Expected: `ota/start OK`, `ota/upload OK`, `device is back online after the OTA reboot`,
  then `OK: OTA flash complete`.
  If it fails: `HTTP 401` means the login does not match `flash.env`. Other errors: read the last lines of the script.
- [ ] **An unauthenticated upload is refused.** Run the OTA acceptance test:
  ```bash
  nohup bash tests/manual/flash_ota_test.sh > /tmp/ota_test.out 2>&1 &
  tail -f /tmp/ota_test.out
  ```
  Expected: `unauthenticated /ota/upload -> 401 (refused)`, and the summary lines end with `0 failed`.
  The Pi reconnects to its own Wi-Fi at the end.
  If it fails: check `/tmp/tankie-ota-test.log` and `/tmp/tankie-ota-serial.log`.
  **The test joins the `tankie-esp` AP, so the Pi drops its normal Wi-Fi and SSH while it runs.**
  That is why it runs in the background.
- [ ] **set_wifi reports the ESP's errors.** Maintenance on. A password of 65
  characters is longer than the ESP allows (64):
  ```bash
  printf 'x%.0s' $(seq 65) | tankie-serial wifi --ssid tankie-lan --pass-stdin
  tankie-serial state          # link_up stays true: the ESP did not reboot
  ```
  Expected: `"ok": false`, `"code": "range"`, `"field": "pass"`, and the error
  `ESP rejected set_wifi: code=range field=pass`. Nothing is stored and the ESP does not reboot.
  If it fails: the firmware may be older than this tree. Check `proto_ok` and re-flash (section 2) if needed.
- [ ] **A Wi-Fi reset keeps the OTA login.** This clears the saved Wi-Fi, so
  you must set it again afterwards.
  ```bash
  tankie-serial wifi --reset
  ```
  Expected: `"ok": true`. The ESP reboots. With no saved Wi-Fi it opens the `tankie-esp` AP. The same
  `OTA_USER`/`OTA_PASS` still work: `OTA_URL=http://192.168.4.1/update bash raspberry_pi/flash_ota.sh`.
  A `401` means the OTA login changed. Set the Wi-Fi again with `tankie-serial wifi --ssid ...` (it prompts for the password).

## 11. Optional: recording human driving

Off by default. It stores camera frames, so enable it only where that is acceptable.
See [AI control: recording human driving](../../docs/ai-control.md#recording-human-driving-issue-196).

- [ ] **Turn it on.** Edit `/etc/tankie/brain.yaml`, set `record_human_drive: true`, then
  ```bash
  sudo systemctl restart tankie-brain
  ```
  Expected: the brain restarts. The config is read at start.
  If it fails: `journalctl -u tankie-brain -n 50`.
- [ ] **Drive in Human mode for about 30 s.** Then check the output.
  ```bash
  ls -l /var/lib/tankie/brain/human_drive.jsonl        # mode -rw------- (0600)
  ls -ld /var/lib/tankie/brain/human_drive_frames      # mode drwx------ (0700)
  ls /var/lib/tankie/brain/human_drive_frames | tail -n 3
  tail -n 1 /var/lib/tankie/brain/human_drive.jsonl
  ```
  Expected: `human_drive.jsonl` grows at up to `record_human_hz` (2 per second). Idle samples are
  skipped. New JPEG frames appear in `human_drive_frames/`. Only Human-mode samples are written.
  If it fails: confirm drive is Human, and check the brain log for `human-drive recording`.
- [ ] **The pause below free space.** Recording pauses when free disk space drops below
  `record_human_min_free_mb` (200 MB). The brain log then says:
  `human-drive recording: paused, N MB free is below record_human_min_free_mb (200 MB); resumes automatically`.
  Expected: this message only when space is low. It resumes when space is back.
  Recording also stops at `record_human_max_mb` (500 MB) without rotating.
- [ ] **Turn it off when done.** Set `record_human_drive: false` and restart `tankie-brain`.
  Delete the recorded files by hand once you no longer need them.

## 12. Latency

Measures the software part of the control path. It never moves the tank. Read
[tools/latency/README.md](../../tools/latency/README.md) first.

- [ ] **Idle.** Nothing else is running.
  ```bash
  UI_PY=/usr/local/lib/tankie/ui-venv/bin/python
  read -rsp "UI password: " TANKIE_UI_PASSWORD; export TANKIE_UI_PASSWORD; echo
  mkdir -p ~/latency
  $UI_PY tools/latency/measure_latency.py --scenario idle -n 100 --out ~/latency/runs.jsonl
  ```
  Expected: a table with `ui_ping`, `ui_control`, `bridge_state` (min, median, p95, max in ms), and exit code 0.
  `bridge_esp_ack` is skipped because `--esp` is not set.
  If it fails: exit code 2 means a bad password or URL. A failed row is reported and the others still run.
- [ ] **Brain running.** `sudo systemctl start tankie-brain`, then the same command with `--scenario brain`.
  Expected: a second line in `~/latency/runs.jsonl`.
- [ ] **Streaming.** Keep the brain running and open the Control tab video in a browser, then run `--scenario brain-stream`.
  Expected: a third line in the same file. Compare the three scenarios with `jq`, as in the tool's README.

## 13. Known limits

- [ ] **Known limit: `/ota/metadata` is not guarded.** It returns hardware info without a login.
  See [OTA](../../docs/ota.md).
- [ ] **Known limit: no control when the Pi is down.** The ESP stops after its 1 s watchdog. Nothing else
  can drive it. This is accepted.
- [ ] **Known limit: the UI user can write the three editable configs (#219).** A root helper is planned.
  Until it lands, a compromised UI process can change `brain.yaml`, `serial_bridge.yaml` and `ui.yaml`.
- [ ] **Known limit: `/etc/tankie/flash.env` is root-only, so a non-root run cannot read an OTA password in it.**
  The flash scripts then warn and use `flash.conf` or the environment (section 10). Keep the login in one
  place. See [OTA](../../docs/ota.md#upload-via-elegantota).

### Reporting results

Post the findings as a comment on #187, or open one issue per failure. Include the
step number, the output you saw, and the matching `journalctl` lines.

---

## See also
- [Manual tests](README.md) — the test harness and the bridge modes table
- [Raspberry Pi](../../raspberry_pi/README.md) — the Pi software, UI and services
- [Testing](../../docs/testing.md) — the automated suites and CI
- [Firmware & data upload](../../docs/ota.md) — OTA login and recovery
- [Latency tool](../../tools/latency/README.md) — the control-path measurement
- [Tankie (home)](../../README.md)
