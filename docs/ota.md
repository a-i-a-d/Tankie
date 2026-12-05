← [Tankie](../README.md) · [Docs index](README.md) · *Firmware & data upload*

# Firmware & data upload

The firmware makes use of [ElegantOTA](https://github.com/ayushsharma82/ElegantOTA),
which allows updating firmware and LittleFS data via the browser over WiFi.
This can be used after installing the firmware once via USB. The ESP serves
no control UI any more (#200); the OTA page is its only web page besides the
pointer page at `/` and the Wi-Fi portal on port 8080.

## Firmware

### Upload via USB
The first upload has to happen via USB and can be done as usual with the
Arduino IDE:
- select **Wemos D1 Mini** as board
- select the USB port it is connected to
- click **Upload**

### Upload via ElegantOTA
The OTA pages need a login (HTTP Digest, issue #201). The default is user
`Tankie`, password `Tankie`. **Change both defaults.** Set your own login with
`tankie-serial ota-auth --user <name>` (see below; `tankie-serial` is the installed
name of `raspberry_pi/serial_bridge/tankie-serial.py`). The Pi config tab's ESP card
does the same with a form (issue #199, part 2).
Then give `flash_ota.sh` the same values. Put the password in
`/etc/tankie/flash.env` on the tank: `setup.sh` writes it `root:root` mode `0600`, so only root
can read it. The flash scripts read it only when they run as root. A run as another user (for
example `pi`) cannot read it: it prints a warning, skips the file, and takes `OTA_USER` /
`OTA_PASS` from the environment (`flash.conf` supplies only defaults). Or set them in the environment for one run:
`OTA_USER=<name> OTA_PASS=<password> bash raspberry_pi/flash_ota.sh`.
`flash.conf` holds only non-secret defaults. It is read from `$TANKIE_FLASH_CONF` if set, else
`raspberry_pi/conf/flash.conf` in your checkout, else `/etc/tankie/flash.conf` (the installed copy
that `setup.sh` writes, `root:root` mode `0644`, so anyone can read it: do not put `OTA_PASS` there).
If you run from a checkout, the checkout's `conf/flash.conf` wins over `/etc/tankie/flash.conf`.
Keep the login in one place so the values do not drift apart.
`flash.env` also holds `TANKIE_SKETCH_DIR` and `TANKIE_FLASH_DIR`, which the helpers
installed in `/usr/local/bin` (`tankie-build`, `tankie-flash`, `tankie-flash-ota`)
need to find the sketch. Run those helpers with `sudo`, or set the four variables in
the environment.

The login guards `/update`, `/ota/start`, `/ota/upload` and `/ota/powersave`.
The ESP challenges with **HTTP Digest** (`WWW-Authenticate: Digest realm="asyncesp"`).
On the stack the firmware is built with (ElegantOTA 4.0.0 + ESPAsyncWebServer 3.1.0)
it rejects **Basic** credentials with 401 even when they are correct. Seen on a real
device on `/ota/powersave` (`curl -u user:pass` gets 401, `curl --digest -u user:pass`
gets 200); the `ota/start` 401 in the bug report has the same cause but was not
re-tested with Digest on hardware. So the scripts must send Digest. `flash_ota.sh` and `tests/manual/flash_ota_test.sh` pass the
login to curl through a 0600 config file (`digest` and `user = "…"`, read with `-K`),
so the password does not appear in the process list.
`/ota/metadata` is **not** guarded by ElegantOTA: it returns hardware info and
flash/sketch sizes without a login (nothing can be flashed through it). This
was read from the upstream ElegantOTA source (`master`), not checked against
4.0.0 on hardware; `tests/manual/flash_ota_test.sh` checks that an
unauthenticated `/ota/upload` is refused with 401.
`tests/ota_digest_mock_test.py` runs `flash_ota.sh` offline against a Digest mock.

In the Arduino IDE, select **Sketch → Export Compiled Binary**. The exported
`.bin` file will end up in the `tankie/build` folder. Upload it
through the ElegantOTA page available at `http://<ip_of_tankie>/update`.

## Data (LittleFS)

Additional to the firmware, files from the [data folder](../tankie/data/) have
to be uploaded as a LittleFS filesystem. The folder holds only the static
pointer page (`index.html`, served at `/`) and the Wi-Fi portal form
(`wifimanager.html`, port 8080).

### Upload via USB
- Install the [LittleFS uploader plugin for Arduino 2.2.1 and higher](https://github.com/earlephilhower/arduino-littlefs-upload)
- In the Arduino IDE press **[Shift]+[Control]+[p]**. A menu will appear, enter
  **littlefs** and click **Upload LittleFS to Pico/ESP...**
- It will create the littlefs `.bin` file and upload it

### Upload via ElegantOTA
Follow the instructions for the USB data upload. It will fail if not connected
via USB, but create the data `.bin` file in the **/tmp** directory. To find the
exact name, look at the console output of the tool in the Arduino IDE. You can
simply copy that file from `/tmp` and upload it via the ElegantOTA UI.

### Changing the OTA login
Set the login from the Pi config tab's ESP card (it sends `set_ota_auth`), or over
the serial bridge with `tankie-serial ota-auth`. Either way, update `OTA_USER` /
`OTA_PASS` for `flash_ota.sh` to match.
Maintenance mode must be on (`maintenance_start: true` in
`serial_bridge.yaml`, or the bridge's maintenance toggle):

```bash
tankie-serial ota-auth --user alice     # prompts for the password (no echo)
printf '%s\n' "$PW" | tankie-serial ota-auth --user alice   # or read one line from stdin
```

The password is never a command-line argument (that would show in `ps`), and
it is never printed. The new login applies at once, with no reboot. The user is
1–32 printable characters with no `:`, and the password is 4–64 printable
characters. Use the new values in `flash.conf` for the next `flash_ota.sh` run.

No reset clears the OTA login. The config-portal reset (POST `reset=1` on :8080)
and `set_wifi reset:true` clear only the Wi-Fi settings. Only `set_ota_auth`
changes the login.

### Forgotten OTA password
Recover it the same way: with the Pi's bridge, maintenance mode on, run
`tankie-serial ota-auth --user <name>` and enter the new password. The config
tab (#199) will do this later. The ESP has no read-back, so the password cannot
be shown. Set the new values in `flash.conf` too.

If the Pi is not available, the only path left is a physical one, and it is
**not tested here**: erase the config sector over USB, e.g.
`esptool.py --port /dev/ttyUSB0 erase_region 0x3FB000 0x1000`. The login falls
back to `Tankie`/`Tankie`, and the Wi-Fi settings are gone too, so set them again
(over serial or the portal). Do this only with the tank on the bench.

> **Why this survives:** the WiFi config is stored in the reserved EEPROM
> flash sector `0x3FB000`, outside the LittleFS data partition, so an
> fs-OTA (even a failed one) does not wipe the network config — see
> [wifi-config.md](wifi-config.md).

---

## See also
- [WiFi configuration](wifi-config.md) — the config that survives an fs-OTA
- [Build](build.md) — how the firmware + data images are produced
- [Tankie (home)](../README.md)
