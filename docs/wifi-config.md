← [Tankie](../README.md) · [Docs index](README.md) · *WiFi configuration*

# WiFi configuration

The firmware does not hard-code WiFi credentials or an `AP_MODE` switch.
Instead it uses a small [WiFiManager](../tankie/wifimanager.h) class
(implemented on top of the already-running `ESPAsyncWebServer`, so it does not
clash with `ElegantOTA` / `ESPAsyncWebServer` the way the `WiFiManager`
library does) — see [issue #21](https://github.com/a-i-a-d/Tankie/issues/21).


On boot the ESP:
1. reads the saved network from the **reserved EEPROM flash sector
   `0x3FB000`** (a dedicated 4 KB sector, see below) and tries to connect in
   **STA mode**;
2. if that fails (or nothing is saved yet) it opens its own access point
   `tankie-esp` (password `tankie1234`) and serves the **setup web page** at
   `http://192.168.4.1:8080` where you can enter the SSID / password / static
   IP / gateway. Saving writes the EEPROM sector and reboots the ESP, retrying
   step 1.

   The setup form runs on a dedicated config server (port **8080**); port 80
   serves only a small pointer page and the OTA page (`/update`). The control
   UI is on the Pi (`http://<pi>:8090/`, #200).

The AP name + password are set in [config.h](../tankie/config.h):
```
#define APSSID "tankie-esp"
#define APPSK  "tankie1234"
```

## Where the network config lives

The saved network is stored in the reserved **EEPROM flash sector `0x3FB000`**
(4 KB), *not* on LittleFS. That sector is outside both the firmware region
(`0x0`) and the LittleFS data partition (`0x200000`), so the config
**survives both firmware OTA and filesystem/data-partition OTA** — a failed or
corrupt fs-OTA no longer wipes the WiFi credentials and strands the ESP on the
`tankie-esp` config portal.

The blob is a small length-prefixed structure (magic + version +
ssid/pass/ip/gateway, plus the OTA login user/pass from version 2 on (issue #201),
and a trailing CRC32) managed by
[`wificfg.h`](../tankie/wificfg.h) / [`wificfg.cpp`](../tankie/wificfg.cpp); a
blank or corrupt sector is detected via the magic + CRC and cleanly falls back
to the config portal. A reset (the portal's reset, or `set_wifi reset:true`)
clears only the Wi-Fi fields and keeps the OTA login (issue #201). A version-1 blob (written before the OTA login existed)
still reads its Wi-Fi fields; it has no OTA login, so the defaults apply.

> **From the Pi UI (issue #199, part 2).** The config tab's ESP card sends `set_wifi`
> (save or reset) and shows the ESP's `get_wifi` reply. Saving reboots the ESP.
> If the new Wi-Fi is wrong, the ESP starts its setup AP `tankie-esp`
> (`tankie1234`, as above). The Pi can still reach it over the serial link:
> set Wi-Fi again from the ESP card. Limits: the SSID is 1–32 bytes, the password
> is empty (open network) or 8–63 bytes, and a static IP needs a gateway.
> See [serial-protocol.md](serial-protocol.md#command-notes) for the replies.
>
> The `set_wifi` / `get_wifi` serial commands write to this **same** sector —
> see [serial-protocol.md](serial-protocol.md) — so the web and serial config
> paths behave identically.
>
> A serial `set_wifi` is acked by the ESP (issue #178): the Pi reports success
> only after the ESP has stored the config, and reports the ESP's `missing`,
> `range` or `overflow` rejection otherwise. An SSID or password with umlauts is
> sent as UTF-8 and stored byte for byte, the same as the portal stores it.

---

## See also
- [Serial control protocol](serial-protocol.md) — `set_wifi` / `get_wifi` over the serial link
- [Firmware & data upload](ota.md) — why the config survives an fs-OTA
- [Tankie (home)](../README.md)
