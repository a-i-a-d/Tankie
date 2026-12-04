// WiFi config blob — issue #54.
//
// The network configuration (SSID / password / static IP / gateway) is
// persisted in the reserved EEPROM flash sector 0x3FB000 (4 KB) instead of
// LittleFS, so it survives BOTH firmware OTA (U_FLASH -> 0x0) and
// filesystem OTA (U_FS -> 0x200000). A failed/corrupt fs-OTA no longer
// strands the ESP on the config-portal AP.
//
// This header is the single source of truth for the blob layout and the
// encode/decode API. It is pure C++ (no flash access) so it is fully
// host-testable; the only file that touches <EEPROM.h> is wificfg.cpp.
//
// Blob layout (little-endian), at the start of the 4 KB sector:
//   offset 0   : uint32 magic   (WIFICFG_MAGIC, "TANE")
//   offset 4   : uint16 version (WIFICFG_VERSION)
//   offset 6   : uint16 ssid_len  + ssid bytes
//   ...        : uint16 pass_len  + pass bytes
//   ...        : uint16 ip_len    + ip bytes   (0 = DHCP)
//   ...        : uint16 gateway_len + gateway bytes
//   ...        : uint16 ota_user_len + ota_user bytes   (version 2 only)
//   ...        : uint16 ota_pass_len + ota_pass bytes   (version 2 only)
//   ...        : uint32 crc32     (IEEE 802.3, over everything above)
//
// Version history (issue #201):
//   1 = Wi-Fi fields only. Still accepted by wifiCfgDecode(): it yields the
//       Wi-Fi fields with empty OTA credentials (-> the defaults). The next
//       save rewrites it as version 2.
//   2 = Wi-Fi fields + OTA username/password (ElegantOTA login).
//
// SSIDs/passwords are short, so the whole blob is well under 256 bytes;
// the remaining ~3.7 KB of the sector is spare room for future config.
#ifndef _TANKIE_WIFICFG_H_
#define _TANKIE_WIFICFG_H_

#include <Arduino.h>
#include <stdint.h>
#include <stddef.h>

// Blob magic + version (compared as little-endian values on the wire).
#define WIFICFG_MAGIC   0x544B4E45u  // "TANE"
#define WIFICFG_VERSION 1u      // legacy: Wi-Fi fields only (decode only)
#define WIFICFG_VERSION_OTA 2u  // current: Wi-Fi + OTA credentials (encode)

// Field length caps (keep the blob well under the 4 KB sector).
#define WIFICFG_MAX_SSID      64
#define WIFICFG_MAX_PASS      64
#define WIFICFG_MAX_IP        16    // "255.255.255.255"
#define WIFICFG_MAX_GATEWAY   16

// OTA (ElegantOTA HTTP Basic) credentials, issue #201. The default login is
// used while no credentials are stored. Change it with `set_ota_auth` over
// serial (or the bridge), or in the config tab later.
#define OTA_DEFAULT_USER "Tankie"
#define OTA_DEFAULT_PASS "Tankie"
#define OTA_MAX_USER     32   // 1..32 printable ASCII, no ':' (Basic auth)
#define OTA_MIN_PASS     4    // 4..64 printable ASCII
#define OTA_MAX_PASS     64

// The in-memory representation of the stored network configuration.
struct WifiCfg {
  String ssid;
  String pass;
  String ip;        // empty or "dhcp" = DHCP
  String gateway;
  String otaUser;   // empty = not stored (decode of a version-1 blob, or blank)
  String otaPass;   // empty = not stored
};

// ---------------------------------------------------------------------------
// Pure codec (fully host-testable, no flash access)
// ---------------------------------------------------------------------------

// Encode a WifiCfg into a version-2 binary blob (magic/version/lengths/fields/CRC32).
// Returns the number of bytes written to `out`, or 0 when a field exceeds
// its cap or `out` is too small.
size_t wifiCfgEncode(const WifiCfg& cfg, uint8_t* out, size_t outSize);

// Decode a binary blob into a WifiCfg. Accepts version 1 (Wi-Fi fields only;
// otaUser/otaPass are left empty) and version 2. Returns true only when the
// magic, version and trailing CRC32 are all valid; false for a blank, corrupt
// or unknown-version sector (so callers can fall back cleanly, never crash).
bool wifiCfgDecode(const uint8_t* in, size_t inSize, WifiCfg* outCfg);

// OTA credential rules (issue #201). Pure checks, shared by the serial
// command. Each returns true when the value is within the rules above.
bool otaUserValid(const char* user);
bool otaPassValid(const char* pass);
bool otaAuthValid(const char* user, const char* pass);   // both

// CRC32 (IEEE 802.3, reflected, poly 0xEDB88320, init/xorout 0xFFFFFFFF)
// over a byte range. Exposed for the host tests.
uint32_t wifiCfgCrc32(const uint8_t* data, size_t len);

// ---------------------------------------------------------------------------
// EEPROM adapter (the only place <EEPROM.h> is used - see wificfg.cpp)
// ---------------------------------------------------------------------------

// Load the config from the EEPROM sector. Returns true when a valid config
// was found, false when the sector is blank/corrupt.
bool wifiCfgLoad(WifiCfg* out);

// Save the config to the EEPROM sector (erase + write). Returns true on
// success. This is the single source of truth for the network config.
// Writes cfg's OTA fields as they are; use wifiCfgSaveWifi() to keep them.
bool wifiCfgSave(const WifiCfg& cfg);

// Save the Wi-Fi fields of cfg, keeping the OTA credentials already stored
// (so a Wi-Fi change never resets the OTA login). Returns true on success.
bool wifiCfgSaveWifi(const WifiCfg& cfg);

// Store new OTA credentials, keeping the stored Wi-Fi fields. The caller must
// have checked them with otaAuthValid(). On a blank sector this writes a blob
// with an empty SSID, which the Wi-Fi code treats as "no config" (portal).
bool wifiCfgSaveOtaAuth(const char* user, const char* pass);

// The OTA credentials to use: the stored ones, or OTA_DEFAULT_USER/PASS when
// none are stored (blank or corrupt sector, or a version-1 blob).
void wifiCfgOtaAuthOrDefault(String* user, String* pass);

// Factory reset of the Wi-Fi part only: blank the SSID/pass/ip/gateway and
// keep the stored OTA login (issue #201). Used by the config-portal reset and
// by set_wifi reset:true. No reset path clears the OTA login: it can only be
// changed with set_ota_auth. Returns true on success.
bool wifiCfgClearWifi();

#endif  // _TANKIE_WIFICFG_H_
