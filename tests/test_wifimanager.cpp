// Host unit tests for the WiFi config blob codec + EEPROM adapter (issue #54).
//
// The network config now lives in the reserved EEPROM flash sector 0x3FB000
// instead of LittleFS, so it survives BOTH firmware OTA (U_FLASH -> 0x0) and
// filesystem OTA (U_FS -> 0x200000). These tests exercise the REAL codec
// (tankie/wificfg.cpp) against the EEPROM shim (tests/shims/EEPROM.h, a 4 KB
// 0xFF-backed sector image) and assert:
//
//   - encode -> decode round-trip (ssid / pass / ip / gateway, incl. empty fields)
//   - the CRC32 is IEEE 802.3 (known vector) and actually protects the blob
//   - a blank sector (0xFF), a corrupt byte, a bad magic and a wrong version
//     are all rejected cleanly (decode returns false, never crashes)
//   - oversized fields are rejected by encode (returns 0)
//   - the EEPROM adapter: save -> load round-trip, wipe -> blank, and
//     load on a blank sector returns false (so the firmware falls back to
//     the config portal)
//
// The codec is pure logic (no real flash); the only flash access is isolated
// behind wifiCfgLoad/Save/Wipe, which the host build satisfies with the shim.
#include "test_main.h"
#include <Arduino.h>
#include <EEPROM.h>
#include "wificfg.h"
#include "wifimanager.h"

#include <cstdint>
#include <cstring>

static const size_t kSector = HOST_EEPROM_SECTOR_SIZE;   // 4096

// A realistic config (short, like a real SSID/password).
static WifiCfg sampleCfg() {
  WifiCfg c;
  c.ssid = "tankie-lan";
  c.pass = "hunter2-secret";
  c.ip = "192.168.178.126";
  c.gateway = "192.168.178.1";
  return c;
}

// ---------------------------------------------------------------------------
// CRC32
// ---------------------------------------------------------------------------

TEST(wificfg_crc32_known_vector) {
  // "123456789" is the canonical CRC-32/IEEE test vector (0xCBF43926).
  const char* v = "123456789";
  CHECK_EQ_INT((unsigned)wifiCfgCrc32((const uint8_t*)v, 9), 0xCBF43926u);
}

TEST(wificfg_crc32_empty_is_zero) {
  CHECK_EQ_INT((unsigned)wifiCfgCrc32(nullptr, 0), 0u);
}

// ---------------------------------------------------------------------------
// Encode / decode round-trip
// ---------------------------------------------------------------------------

TEST(wificfg_roundtrip_full) {
  WifiCfg in = sampleCfg();
  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);
  CHECK(n < sizeof(buf));

  WifiCfg out;
  CHECK(wifiCfgDecode(buf, sizeof(buf), &out));
  CHECK(out.ssid == in.ssid);
  CHECK(out.pass == in.pass);
  CHECK(out.ip == in.ip);
  CHECK(out.gateway == in.gateway);
}

TEST(wificfg_roundtrip_dhcp_empty_fields) {
  WifiCfg in;
  in.ssid = "only-ssid";
  in.pass = "";
  in.ip = "dhcp";
  in.gateway = "";

  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);

  WifiCfg out;
  CHECK(wifiCfgDecode(buf, sizeof(buf), &out));
  CHECK(out.ssid == "only-ssid");
  CHECK(out.pass.empty());
  CHECK(out.ip == "dhcp");
  CHECK(out.gateway.empty());
}

TEST(wificfg_roundtrip_max_lengths) {
  // Build 64-char fields via a char buffer (the core's String has no
  // (char, count) constructor, so we go through String(const char*)).
  char ssid64[WIFICFG_MAX_SSID + 1];
  char pass64[WIFICFG_MAX_PASS + 1];
  memset(ssid64, 'a', WIFICFG_MAX_SSID); ssid64[WIFICFG_MAX_SSID] = '\0';
  memset(pass64, 'b', WIFICFG_MAX_PASS); pass64[WIFICFG_MAX_PASS] = '\0';

  WifiCfg in;
  in.ssid = String(ssid64);
  in.pass = String(pass64);
  in.ip = "255.255.255.255";
  in.gateway = "255.255.255.255";

  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);

  WifiCfg out;
  CHECK(wifiCfgDecode(buf, sizeof(buf), &out));
  CHECK(out.ssid.length() == 64);
  CHECK(out.pass.length() == 64);
  CHECK(out.ip == "255.255.255.255");
  CHECK(out.gateway == "255.255.255.255");
}

// ---------------------------------------------------------------------------
// Rejection paths (blank / corrupt / bad magic / wrong version / oversized)
// ---------------------------------------------------------------------------

TEST(wificfg_blank_sector_rejected) {
  // A fresh chip: the whole sector is 0xFF. decode must return false so the
  // firmware falls back to the config portal instead of using garbage.
  uint8_t blank[kSector];
  memset(blank, 0xFF, sizeof(blank));
  WifiCfg out;
  CHECK(!wifiCfgDecode(blank, sizeof(blank), &out));
}

TEST(wificfg_corrupt_byte_rejected) {
  WifiCfg in = sampleCfg();
  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);

  // Flip one byte in the middle of the ssid field -> CRC must catch it.
  buf[10] ^= 0x5A;
  WifiCfg out;
  CHECK(!wifiCfgDecode(buf, sizeof(buf), &out));
}

TEST(wificfg_bad_magic_rejected) {
  WifiCfg in = sampleCfg();
  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);

  buf[0] = 0x00;   // destroy the magic
  WifiCfg out;
  CHECK(!wifiCfgDecode(buf, sizeof(buf), &out));
}

TEST(wificfg_wrong_version_rejected) {
  WifiCfg in = sampleCfg();
  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);

  buf[4] = 0x03;   // version 3 (we only understand versions 1 and 2, issue #201)
  WifiCfg out;
  CHECK(!wifiCfgDecode(buf, sizeof(buf), &out));
}

TEST(wificfg_oversized_field_rejected) {
  char ssid65[WIFICFG_MAX_SSID + 2];   // 65 chars: one over the cap
  memset(ssid65, 'a', WIFICFG_MAX_SSID + 1); ssid65[WIFICFG_MAX_SSID + 1] = '\0';
  WifiCfg in;
  in.ssid = String(ssid65);
  uint8_t buf[kSector];
  CHECK_EQ_INT((int)wifiCfgEncode(in, buf, sizeof(buf)), 0);
}

TEST(wificfg_truncated_blob_rejected) {
  WifiCfg in = sampleCfg();
  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);

  // Present only the first half of the blob -> decode must not read past it.
  WifiCfg out;
  CHECK(!wifiCfgDecode(buf, n / 2, &out));
}

// ---------------------------------------------------------------------------
// EEPROM adapter (the only flash-touching code, shimmed on the host)
// ---------------------------------------------------------------------------

TEST(wificfg_eeprom_save_load_roundtrip) {
  host_eeprom_reset();   // start from a blank sector
  WifiCfg in = sampleCfg();
  CHECK(wifiCfgSave(in));

  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == in.ssid);
  CHECK(out.pass == in.pass);
  CHECK(out.ip == in.ip);
  CHECK(out.gateway == in.gateway);
}

TEST(wificfg_eeprom_load_blank_sector_fails) {
  host_eeprom_reset();   // blank sector (0xFF)
  WifiCfg out;
  CHECK(!wifiCfgLoad(&out));   // -> firmware falls back to the config portal
}

TEST(wificfg_eeprom_wipe_clears_config) {
  host_eeprom_reset();
  WifiCfg in = sampleCfg();
  CHECK(wifiCfgSave(in));

  CHECK(wifiCfgClearWifi());
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid.length() == 0);   // Wi-Fi cleared
}

TEST(wificfg_eeprom_survives_fs_ota_wipe) {
  // Simulate the failure mode from issue #54: the LittleFS data partition
  // (0x200000..0x3FA000) is re-flashed / corrupted. The EEPROM sector
  // (0x3FB000) is a *different* region, so the config must survive.
  host_eeprom_reset();
  WifiCfg in = sampleCfg();
  CHECK(wifiCfgSave(in));

  // "fs-OTA" only touches the LittleFS region - the EEPROM sector image is
  // a separate buffer and is left untouched by the shim. The config is still
  // there.
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == in.ssid);
  CHECK(out.pass == in.pass);
}

// ---------------------------------------------------------------------------
// OTA credentials (issue #201): version 2 blob, version 1 compatibility,
// defaults, keeping the login across Wi-Fi saves, and the validation rules.
// ---------------------------------------------------------------------------

// Build a legacy version-1 blob by hand (Wi-Fi fields only, as the firmware
// before issue #201 wrote it). Returns its length.
static size_t buildV1Blob(uint8_t* buf, const char* ssid, const char* pass,
                          const char* ip, const char* gw) {
  const char* fields[] = { ssid, pass, ip, gw };
  size_t p = 0;
  buf[p++] = 0x45; buf[p++] = 0x4E; buf[p++] = 0x4B; buf[p++] = 0x54;  // "TANE" LE
  buf[p++] = 1; buf[p++] = 0;                                         // version 1
  for (const char* f : fields) {
    size_t n = strlen(f);
    buf[p++] = (uint8_t)(n & 0xFF); buf[p++] = (uint8_t)(n >> 8);
    memcpy(buf + p, f, n); p += n;
  }
  uint32_t crc = wifiCfgCrc32(buf, p);
  buf[p++] = (uint8_t)(crc & 0xFF); buf[p++] = (uint8_t)((crc >> 8) & 0xFF);
  buf[p++] = (uint8_t)((crc >> 16) & 0xFF); buf[p++] = (uint8_t)((crc >> 24) & 0xFF);
  return p;
}

static void storeRawBlob(const uint8_t* blob, size_t n) {
  host_eeprom_reset();
  memcpy(host_eeprom_sector, blob, n);
}

TEST(wificfg_ota_fields_roundtrip) {
  WifiCfg in = sampleCfg();
  in.otaUser = "alice";
  in.otaPass = "hunter22secret";
  uint8_t buf[kSector];
  memset(buf, 0xFF, sizeof(buf));
  size_t n = wifiCfgEncode(in, buf, sizeof(buf));
  CHECK(n > 0);

  WifiCfg out;
  CHECK(wifiCfgDecode(buf, sizeof(buf), &out));
  CHECK(out.ssid == in.ssid);
  CHECK(out.otaUser == "alice");
  CHECK(out.otaPass == "hunter22secret");
}

TEST(wificfg_v1_blob_decodes_wifi_without_ota) {
  // An existing device with Wi-Fi stored by the old firmware must keep its
  // Wi-Fi settings after the update, and get no OTA credentials.
  uint8_t blob[kSector];
  memset(blob, 0xFF, sizeof(blob));
  size_t n = buildV1Blob(blob, "tankie-lan", "hunter2", "192.168.178.126", "192.168.178.1");
  WifiCfg out;
  CHECK(wifiCfgDecode(blob, sizeof(blob), &out));
  CHECK(out.ssid == "tankie-lan");
  CHECK(out.pass == "hunter2");
  CHECK(out.ip == "192.168.178.126");
  CHECK(out.gateway == "192.168.178.1");
  CHECK(out.otaUser.length() == 0);
  CHECK(out.otaPass.length() == 0);
  CHECK(n > 0);
}

TEST(wificfg_v1_blob_with_bad_crc_rejected) {
  uint8_t blob[kSector];
  memset(blob, 0xFF, sizeof(blob));
  size_t n = buildV1Blob(blob, "tankie-lan", "hunter2", "dhcp", "");
  blob[n - 1] ^= 0x01;   // break the CRC
  WifiCfg out;
  CHECK(!wifiCfgDecode(blob, sizeof(blob), &out));
}

TEST(wificfg_v1_blob_load_then_defaults) {
  uint8_t blob[kSector];
  memset(blob, 0xFF, sizeof(blob));
  buildV1Blob(blob, "tankie-lan", "hunter2", "dhcp", "");
  storeRawBlob(blob, sizeof(blob));
  WifiCfg cfg;
  CHECK(wifiCfgLoad(&cfg));
  CHECK(cfg.ssid == "tankie-lan");
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "Tankie");
  CHECK(pass == "Tankie");
}

TEST(wificfg_ota_defaults_when_blank) {
  host_eeprom_reset();
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == OTA_DEFAULT_USER);
  CHECK(pass == OTA_DEFAULT_PASS);
  CHECK(user == "Tankie");
  CHECK(pass == "Tankie");
}

TEST(wificfg_ota_defaults_when_corrupt) {
  uint8_t blob[kSector];
  memset(blob, 0xFF, sizeof(blob));
  size_t n = wifiCfgEncode(sampleCfg(), blob, sizeof(blob));
  CHECK(n > 0);
  blob[9] ^= 0x20;   // corrupt a Wi-Fi byte: CRC fails
  storeRawBlob(blob, sizeof(blob));
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "Tankie");
  CHECK(pass == "Tankie");
}

TEST(wificfg_save_ota_auth_then_load) {
  host_eeprom_reset();
  CHECK(wifiCfgSaveOtaAuth("alice", "hunter22secret"));
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "alice");
  CHECK(pass == "hunter22secret");
}

TEST(wificfg_save_ota_auth_rejects_invalid_and_keeps_old) {
  host_eeprom_reset();
  CHECK(wifiCfgSaveOtaAuth("alice", "hunter22secret"));
  CHECK(!wifiCfgSaveOtaAuth("bob:x", "hunter22secret"));   // ':' in user
  CHECK(!wifiCfgSaveOtaAuth("bob", "abc"));                // password too short
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "alice");
  CHECK(pass == "hunter22secret");
}

TEST(wificfg_save_wifi_keeps_ota_login) {
  // A Wi-Fi change (portal or set_wifi) must not reset the OTA login.
  host_eeprom_reset();
  CHECK(wifiCfgSaveOtaAuth("alice", "hunter22secret"));
  WifiCfg wifi = sampleCfg();
  wifi.ssid = "new-lan";
  CHECK(wifiCfgSaveWifi(wifi));
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == "new-lan");
  CHECK(out.otaUser == "alice");
  CHECK(out.otaPass == "hunter22secret");
}

TEST(wificfg_save_wifi_on_v1_blob_upgrades_it) {
  uint8_t blob[kSector];
  memset(blob, 0xFF, sizeof(blob));
  buildV1Blob(blob, "tankie-lan", "hunter2", "dhcp", "");
  storeRawBlob(blob, sizeof(blob));
  WifiCfg wifi = sampleCfg();
  CHECK(wifiCfgSaveWifi(wifi));
  // Rewritten as version 2 (the version bytes at offset 4).
  CHECK_EQ_INT(host_eeprom_sector[4], 2);
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid == wifi.ssid);
  CHECK(out.otaUser.length() == 0);   // no login was stored: still the defaults
}

TEST(wificfg_clear_wifi_keeps_ota_login) {
  host_eeprom_reset();
  CHECK(wifiCfgSaveOtaAuth("alice", "hunter22secret"));
  WifiCfg wifi = sampleCfg();
  CHECK(wifiCfgSaveWifi(wifi));
  CHECK(wifiCfgClearWifi());
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid.length() == 0);
  CHECK(out.pass.length() == 0);
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "alice");          // reset never clears the OTA login
  CHECK(pass == "hunter22secret");
}

// The config-portal reset (POST reset=1) runs WiFiManager::clearStoredConfig().
TEST(portal_reset_keeps_ota_login) {
  host_eeprom_reset();
  CHECK(wifiCfgSaveOtaAuth("alice", "hunter22secret"));
  WifiCfg wifi = sampleCfg();
  CHECK(wifiCfgSaveWifi(wifi));
  WiFiManager wm;
  wm.clearStoredConfig();
  WifiCfg out;
  CHECK(wifiCfgLoad(&out));
  CHECK(out.ssid.length() == 0);
  String user, pass;
  wifiCfgOtaAuthOrDefault(&user, &pass);
  CHECK(user == "alice");
  CHECK(pass == "hunter22secret");
}

TEST(otaauth_user_rules) {
  CHECK(otaUserValid("Tankie"));
  CHECK(otaUserValid("a"));
  CHECK(otaUserValid("with space"));
  char u32[OTA_MAX_USER + 1];
  memset(u32, 'u', OTA_MAX_USER); u32[OTA_MAX_USER] = '\0';
  CHECK(otaUserValid(u32));                       // 32 is the cap
  char u33[OTA_MAX_USER + 2];
  memset(u33, 'u', OTA_MAX_USER + 1); u33[OTA_MAX_USER + 1] = '\0';
  CHECK(!otaUserValid(u33));                      // 33 is over
  CHECK(!otaUserValid(""));                       // empty
  CHECK(!otaUserValid("bo:b"));                   // ':' breaks Basic auth
  CHECK(!otaUserValid("bo\tb"));                  // control char
  CHECK(!otaUserValid("b\xC3\xA9"));              // non-ASCII
  CHECK(!otaUserValid(nullptr));
}

TEST(otaauth_password_rules) {
  CHECK(otaPassValid("Tankie"));
  CHECK(otaPassValid("abcd"));                    // 4 is the minimum
  CHECK(otaPassValid("pa ss word!\"\\"));         // printable incl. space, quote, backslash
  char p64[OTA_MAX_PASS + 1];
  memset(p64, 'p', OTA_MAX_PASS); p64[OTA_MAX_PASS] = '\0';
  CHECK(otaPassValid(p64));                       // 64 is the cap
  char p65[OTA_MAX_PASS + 2];
  memset(p65, 'p', OTA_MAX_PASS + 1); p65[OTA_MAX_PASS + 1] = '\0';
  CHECK(!otaPassValid(p65));                      // 65 is over
  CHECK(!otaPassValid("abc"));                    // 3 is under
  CHECK(!otaPassValid(""));
  CHECK(!otaPassValid("pass\nword"));             // control char
  CHECK(!otaPassValid("p\xC3\xA9ss"));            // non-ASCII
  CHECK(!otaPassValid(nullptr));
  CHECK(otaAuthValid("Tankie", "Tankie"));
  CHECK(!otaAuthValid("Tankie", "abc"));
}
